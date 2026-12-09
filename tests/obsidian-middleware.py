#!/usr/bin/env python3
"""Boundary and content regressions for the wiki Python middleware."""

import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import unquote
from unittest.mock import patch

middleware = Path(sys.argv[1]).resolve()


def run(script: Path, *args: str, ok: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        [sys.executable, str(script), *map(str, args)],
        text=True, capture_output=True, check=False,
    )
    if ok and result.returncode:
        raise AssertionError(f"{script.name} unexpectedly failed: {result.stderr}")
    if not ok and result.returncode == 0:
        raise AssertionError(f"{script.name} unexpectedly succeeded: {args}")
    return result


with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    topic = wiki / "topic"
    outside = root / "outside"
    topic.mkdir(parents=True)
    outside.mkdir()
    (wiki / ".raw").mkdir()
    page = topic / "page.md"
    page.write_text('---\ntype: note\ntitle: "A [link]"\n'
                    'description: >\n  first line\n  second line\n---\n[[dest]]\n')
    (wiki / "dest.md").write_text("---\ntype: note\ntitle: Dest\n---\n")
    foreign = outside / "foreign.md"
    foreign.write_text("---\ntype: note\n---\n[[dest]]\n")
    (wiki / "alias").symlink_to(outside, target_is_directory=True)
    (wiki / "foreign.md").symlink_to(foreign)

    guard = middleware / "guard.py"
    run(guard, root, "wiki/topic/page.md")
    run(guard, root, "wiki/_plan.md")
    run(guard, "--if-wiki", root, "outside/other.md")
    for blocked in (".raw/secret.env", ".obsidian/app.json", ".vault-meta/cache", ".git/config",
                    "wiki/index.md", "wiki/topic/index.md", "wiki/topic/INDEX.MD", "wiki/log.md",
                    "wiki/topic/log.md", "wiki/topic/Log.MD", "wiki/.raw/secret.env",
                    "wiki/alias/new.md", "wiki/foreign.md", "wiki/../outside/foreign.md"):
        run(guard, root, blocked, ok=False)
    # Destination-based protections apply even when the caller is in another workspace.
    caller = Path(temp) / "caller"
    caller.mkdir()
    run(guard, "--if-wiki", root, str(root / ".obsidian" / "app.json"), ok=False)
    run(guard, "--if-wiki", root, str(root / "wiki" / "topic" / "page.md"))
    case_wiki = root / "WIKI"
    if case_wiki.exists() and case_wiki.samefile(wiki):
        run(guard, "--if-wiki", root, str(case_wiki / "index.md"), ok=False)
        run(guard, "--if-wiki", root, str(case_wiki / "topic" / "page.md"), ok=False)
    else:
        # Linux must not treat a distinct WIKI/ directory spelling as wiki/.
        run(guard, "--if-wiki", root, str(case_wiki / "ordinary.md"))
    prefix_alias = root.parent / root.name.swapcase()
    if prefix_alias.exists() and prefix_alias.samefile(root):
        run(guard, "--if-wiki", root, str(prefix_alias / "wiki" / "index.md"), ok=False)
        run(guard, "--if-wiki", root, str(prefix_alias / "wiki" / "topic" / "page.md"), ok=False)
    # Protected selected-vault roots remain blocked when symlinked outside or
    # into an otherwise writable area of the selected vault.
    unprotected = root / "unprotected"
    unprotected.mkdir()
    for protected_name in (".raw", ".obsidian", ".vault-meta", ".git"):
        link = root / protected_name
        for destination in (outside, unprotected):
            sentinel = destination / f"{protected_name[1:]}-sentinel.json"
            sentinel.write_text("must remain protected\\n")
            link.symlink_to(destination, target_is_directory=True)
            run(guard, "--if-wiki", root, str(link / sentinel.name), ok=False)
            assert sentinel.read_text() == "must remain protected\\n"
            link.unlink()
    # The supported macOS /var prefix alias remains recognized for normal and protected paths.
    alias_root = str(root.resolve())
    if sys.platform == "darwin" and alias_root.startswith("/private/var/"):
        alias_root = alias_root.replace("/private/var/", "/var/", 1)
        assert Path(alias_root).resolve() == root.resolve()
        run(guard, "--if-wiki", alias_root, str(Path(alias_root) / ".obsidian" / "app.json"), ok=False)
        run(guard, "--if-wiki", alias_root, str(Path(alias_root) / "wiki/topic/page.md"))
    run(guard, "--if-wiki", root, page)

    validator = middleware / "validate.py"
    run(validator, page)
    invalid = wiki / "invalid.md"
    invalid.write_text("---\ntype: note\n---not-a-delimiter\n")
    run(validator, invalid, ok=False)
    invalid.unlink()
    invalid.write_text('---\ntype: note\nlast_updated: 2026-99-99\n---\n')
    result = run(validator, invalid, ok=False)
    validation = json.loads(result.stderr)
    assert validation['valid'] is False
    assert validation['errors'][0]['field'] == 'yaml'
    run(middleware / "sync.py", root)
    assert "[invalid](./invalid.md)" in (wiki / "index.md").read_text()
    invalid.unlink()

    source_forms = {
        "minimal": "type: source\n",
        "canonical": "type: source\nresource: https://example.test/reference\nretrieved: 2026-01-01\n",
        "bundle": "type: source\nsources:\n  - id: first\n    resource: https://example.test/a\n"
                  "  - id: second\n    resource: .raw/example.txt\ningested: 2026-01-02\n",
        "unknown": "type: source\nresource: https://example.test/history\nretrieval_status: unknown\n",
        "unavailable": "type: source\nsources:\n  - id: unavailable-original\nretrieval_status: unavailable\n",
        "local": "type: source\nresource: .raw/example.txt\nproducer_specific: {state: partial}\n",
        "session": "type: source\nsources:\n  - id: selected-session-turn\nobserved: 2026-01-01\n",
        "session-v03": "type: source\nsources:\n  - id: selected-session-turn\n    resource: session:example-session/turn-4\n"
                       "observed: 2026-01-01\n",
        "legacy-url": "type: source\nsource_url: https://example.test/legacy\n",
        "legacy-scalar": "type: source\nsources: https://example.test/legacy\n",
        "legacy-list": "type: source\nsources: [legacy-a, legacy-b]\n",
    }
    # The bundle sync generates declares 0.3, where every `sources` mapping needs `resource` and scalar or string-list
    # `sources` are refused. Those shapes stay valid under dual-read in a bundle that still declares 0.2.
    legacy_forms = {"unavailable", "session", "legacy-scalar", "legacy-list"}
    assert (wiki / "index.md").read_text().startswith('---\nokf_version: "0.3"\n---\n')
    fixture = wiki / "source-fixture.md"
    with tempfile.TemporaryDirectory() as legacy_temp:
        legacy_wiki = Path(legacy_temp) / "wiki"
        legacy_wiki.mkdir()
        (legacy_wiki / "index.md").write_text('---\nokf_version: "0.2"\n---\n')
        for name, fields in source_forms.items():
            content = f"---\n{fields}---\nSynthetic source: {name}.\n"
            fixture.write_text(content)
            refused = run(validator, fixture, ok=name not in legacy_forms)
            if name in legacy_forms:
                # The refusal names the missing `resource` or the migration command.
                assert "resource" in refused.stderr or "okf-upgrade" in refused.stderr, (name, refused.stderr)
            assert fixture.read_text() == content
            # Every form, legacy or not, stays valid in a bundle that declares 0.2 (dual-read).
            run(validator, fixture, "--wiki", legacy_wiki)
    for fields in ("resource: https://example.test/no-type\n", "type: source\nresource: []\n",
                   "type: source\nsource_url: []\n", "type: source\nsources: [{}]\n"):
        fixture.write_text(f"---\n{fields}---\nInvalid source metadata.\n")
        run(validator, fixture, ok=False)
    fixture.unlink()

    sync = middleware / "sync.py"
    for directory in ("../outside", "alias"):
        run(sync, root, "--dir", directory, ok=False)
    assert not (outside / "index.md").exists()
    run(sync, root)
    index = (wiki / "index.md").read_text()
    assert "[alias/]" not in index and "[foreign]" not in index
    assert "[A \\[link\\]](./page.md) - first line second line" in (topic / "index.md").read_text()
    assert "<!-- Generated by OKF middleware; do not edit. -->" in index
    assert "<!-- Generated by OKF middleware; do not edit. -->" in (topic / "index.md").read_text()
    assert "[topic/](./topic/index.md)" in index
    lint = json.loads(run(middleware / "lint.py", root).stdout)
    assert not lint["stale_index_entries"] and not lint["dead_links"]


with tempfile.TemporaryDirectory() as temp:
    sys.path.insert(0, str(middleware))
    import sync as sync_module

    root = Path(temp) / "vault"
    wiki = root / "wiki"
    nested = wiki / "nested"
    nested.mkdir(parents=True)
    page = nested / "page.md"
    page.write_text("---\ntype: note\n---\n")
    outside = root / "outside.md"
    outside.write_text("user data must survive\\n")
    (nested / "index.md").symlink_to(outside)

    sync = middleware / "sync.py"
    result = run(sync, root, "--dry-run", ok=False)
    assert outside.read_text() == "user data must survive\\n"
    assert "[ERROR]" in result.stdout
    result = run(sync, root, ok=False)
    assert outside.read_text() == "user data must survive\\n"
    assert "[ERROR]" in result.stdout

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    nested = root / "wiki" / "nested"
    nested.mkdir(parents=True)
    (nested / "page.md").write_text("---\ntype: note\n---\n")
    (nested / "index.md").mkdir()

    sync = middleware / "sync.py"
    result = run(sync, root, "--dir", "nested", ok=False)
    assert "[ERROR]" in result.stdout
    result = run(sync, root, ok=False)
    assert "[ERROR]" in result.stdout

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    nested = root / "wiki" / "nested"
    nested.mkdir(parents=True)
    (nested / "page.md").write_text("---\\ntype: note\\n---\\n")
    index = nested / "index.md"
    original = "Handwritten content\\n"
    index.write_text(original)
    sync = middleware / "sync.py"
    result = run(sync, root, "--dir", "nested", ok=False)
    assert "unmarked index differs" in result.stdout
    assert index.read_text() == original
    result = run(sync, root, ok=False)
    assert "unmarked index differs" in result.stdout
    assert index.read_text() == original

    index.unlink()
    run(sync, root, "--dir", "nested")
    assert "<!-- Generated by OKF middleware; do not edit. -->" in index.read_text()
    (nested / "another.md").write_text("---\\ntype: note\\n---\\n")
    run(sync, root, "--dir", "nested")
    generated = index.read_text()
    assert "(./another.md)" in generated
    index.write_text(generated.replace(
        "<!-- Generated by OKF middleware; do not edit. -->\n", "", 1))
    legacy_bytes = index.read_bytes()
    run(sync, root, "--dir", "nested")
    assert index.read_bytes() == legacy_bytes

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    page = wiki / "page.md"
    page.write_text('---\ntype: note\ntitle: Original\n---\n')
    sync = middleware / "sync.py"
    run(sync, root)
    index = wiki / "index.md"
    index.write_text(index.read_text() + "\nuser-authored navigation\n")
    expected = index.read_bytes()
    page.write_text('---\ntype: note\ntitle: Updated\n---\n')
    result = run(sync, root, ok=False)
    assert "unowned dirty bytes" in result.stdout
    assert index.read_bytes() == expected

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    page = wiki / "page.md"
    page.write_text('---\ntype: note\ntitle: Original\n---\n')
    sync = middleware / "sync.py"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True)
    run(sync, root)
    subprocess.run(["git", "-C", str(root), "add", "wiki"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "baseline"], check=True)

    page.write_text('---\ntype: note\ntitle: Updated\n---\n')
    structured = json.loads(run(sync, root, "--json").stdout)
    assert any(change["path"] == "wiki/index.md" and change["before"] and change["after"]
               for change in structured["changes"])
    metadata_dir = Path(subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "--absolute-git-dir"], text=True).strip())
    assert (metadata_dir / "okf-index-ownership.json").exists()
    assert not (root / "okf-index-ownership.json").exists()

    # Ignored untracked indexes have no Git baseline; owner edits must not be adopted.
    ignored = Path(temp) / "ignored-vault"
    ignored_wiki = ignored / "wiki"
    ignored_wiki.mkdir(parents=True)
    ignored_page = ignored_wiki / "page.md"
    ignored_page.write_text('---\ntype: note\ntitle: Initial\n---\n')
    subprocess.run(["git", "init", "-q", str(ignored)], check=True)
    subprocess.run(["git", "-C", str(ignored), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(ignored), "config", "user.email", "test@example.invalid"], check=True)
    (ignored / ".gitignore").write_text("/wiki/index.md\n")
    subprocess.run(["git", "-C", str(ignored), "add", ".gitignore", "wiki/page.md"], check=True)
    subprocess.run(["git", "-C", str(ignored), "commit", "-qm", "baseline"], check=True)
    run(sync, ignored)
    ignored_index = ignored_wiki / "index.md"
    ignored_index.write_bytes(ignored_index.read_bytes() + b"\nmanual ignored navigation\n")
    ignored_edit = ignored_index.read_bytes()
    ignored_page.write_text('---\ntype: note\ntitle: Updated\n---\n')
    ignored_result = run(sync, ignored, ok=False)
    assert "unowned dirty bytes" in ignored_result.stdout
    assert ignored_index.read_bytes() == ignored_edit

    # Empty-directory removal must preserve ignored indexes with owner edits too.
    ignored_page.unlink()
    ignored_removal = run(sync, ignored, ok=False)
    assert "unowned dirty bytes" in ignored_removal.stdout
    assert ignored_index.read_bytes() == ignored_edit

    # A marker is not ownership: preserve a relevant user-edited index even
    # when the marker remains and the page makes that directory relevant.
    index = wiki / "index.md"
    owner_inode = index.stat().st_ino
    forged = index.read_text() + "\nmanual-index-note\n"
    index.write_text(forged)
    assert index.stat().st_ino == owner_inode, "same-inode content change injection did not hold inode"
    page.write_text('---\ntype: note\ntitle: Newer\n---\n')
    result = run(sync, root, ok=False)
    assert "unowned dirty bytes" in result.stdout
    assert index.read_text() == forged

    # Once attributed, even an in-place edit that preserves the inode invalidates
    # the journal fingerprint and cannot be silently regenerated over.
    # Restore the clean committed preimage, then let middleware generate and
    # journal a fresh postimage before mutating that same inode.
    subprocess.run(["git", "-C", str(root), "checkout", "HEAD", "--", "wiki/index.md"], check=True)
    page.write_text('---\ntype: note\ntitle: Final\n---\n')
    run(sync, root)
    generated = index.read_bytes()
    inode = index.stat().st_ino
    index.write_bytes(generated + b"\nuser edit in place\n")
    assert index.stat().st_ino == inode
    edited = index.read_bytes()
    page.write_text('---\ntype: note\ntitle: Another\n---\n')
    result = run(sync, root, ok=False)
    assert "unowned dirty bytes" in result.stdout
    assert index.read_bytes() == edited

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    page = wiki / "page.md"
    page.write_text('---\ntype: note\ntitle: Initial\n---\n')
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "wiki/page.md"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "page baseline"], check=True)
    index = wiki / "index.md"
    forged = "<!-- Generated by OKF middleware; do not edit. -->\nforged output\n"
    index.write_text(forged)
    page.write_text('---\ntype: note\ntitle: Updated\n---\n')
    result = run(middleware / "sync.py", root, ok=False)
    assert "unowned dirty bytes" in result.stdout
    assert index.read_text() == forged

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    page = wiki / "page.md"
    page.write_text('---\ntype: note\ntitle: Initial\n---\n')
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True)
    run(middleware / "sync.py", root)
    outside = Path(temp) / "outside-journal.json"
    outside.write_text("preserve journal target\\n")
    metadata_dir = Path(subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "--absolute-git-dir"], text=True).strip())
    (metadata_dir / "okf-index-ownership.json").unlink()
    (metadata_dir / "okf-index-ownership.json").symlink_to(outside)
    page.write_text('---\ntype: note\ntitle: Updated\n---\n')
    result = run(middleware / "sync.py", root, ok=False)
    assert outside.read_text() == "preserve journal target\\n"
    assert (metadata_dir / "okf-index-ownership.json").is_symlink()
    assert "ERROR" in result.stdout

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    empty = root / "wiki" / "empty"
    empty.mkdir(parents=True)
    index = empty / "index.md"
    index.write_text("handwritten index\\n")
    result = run(middleware / "sync.py", root, ok=False)
    assert "unmarked index" in result.stdout
    assert index.read_text() == "handwritten index\\n"

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    page = wiki / "page.md"
    page.write_text('---\ntype: note\ntitle: Initial\n---\n')
    run(middleware / "sync.py", root)
    journal = root / ".vault-meta/okf-index-ownership.json"
    lock = root / ".vault-meta/okf-index-ownership.lock"
    assert journal.is_file() and lock.is_file()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    page.write_text('---\ntype: note\ntitle: Updated\n---\n')
    index_before = (wiki / "index.md").read_bytes()
    result = run(middleware / "sync.py", root, "--json", ok=False)
    diagnostic = json.loads(result.stdout)
    assert len(diagnostic["results"]) == 1
    assert diagnostic["results"][0]["status"] == "ERROR"
    assert diagnostic["results"][0]["path"] == ".vault-meta"
    detail = diagnostic["results"][0]["detail"]
    assert "unignored ownership metadata" in detail
    assert str(journal) in detail and str(lock) in detail
    assert "safely preserve the files" in detail
    assert "exact .vault-meta ignore rule" in detail
    assert "untrack any tracked file" in detail
    assert diagnostic["changes"] == []
    assert (wiki / "index.md").read_bytes() == index_before
    assert journal.is_file() and lock.is_file()

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    page = wiki / "page.md"
    page.write_text('---\ntype: note\ntitle: Initial\n---\n')
    run(middleware / "sync.py", root)
    journal = root / ".vault-meta/okf-index-ownership.json"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".gitignore").write_text("/.vault-meta/\n")
    page.write_text('---\ntype: note\ntitle: Updated\n---\n')
    run(middleware / "sync.py", root)
    assert "[Updated](./page.md)" in (wiki / "index.md").read_text()
    assert journal.is_file()

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    page = wiki / "page.md"
    page.write_text('---\ntype: note\ntitle: Initial\n---\n')
    run(middleware / "sync.py", root)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", ".vault-meta/okf-index-ownership.json"], check=True)
    result = run(middleware / "sync.py", root, ok=False)
    assert "tracked ownership metadata" in result.stdout

with tempfile.TemporaryDirectory() as temp:
    repository = Path(temp) / "repository"
    nested = repository / "nested-vault"
    (nested / "wiki").mkdir(parents=True)
    page = nested / "wiki/page.md"
    page.write_text('---\ntype: note\ntitle: Initial\n---\n')
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    result = run(middleware / "sync.py", nested, ok=False)
    assert "unignored ownership metadata" in result.stdout
    (repository / ".gitignore").write_text("/nested-vault/.vault-meta/\n")
    run(middleware / "sync.py", nested)
    page.write_text('---\ntype: note\ntitle: Updated\n---\n')
    run(middleware / "sync.py", nested)
    assert "[Updated](./page.md)" in (nested / "wiki/index.md").read_text()

with tempfile.TemporaryDirectory() as temp:
    repository = Path(temp) / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    (repository / ".gitignore").write_text("/.vault-meta/\n")
    (repository / "wiki").mkdir()
    (repository / "wiki/page.md").write_text('---\ntype: note\ntitle: Linked\n---\n')
    subprocess.run(["git", "-C", str(repository), "add", ".gitignore", "wiki"], check=True)
    subprocess.run(["git", "-C", str(repository), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(repository), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repository), "commit", "-qm", "base"], check=True)
    linked = Path(temp) / "linked-worktree"
    subprocess.run(["git", "-C", str(repository), "worktree", "add", "-q", "-b", "linked", str(linked)], check=True)
    run(middleware / "sync.py", linked)
    linked_git_dir = Path(subprocess.check_output(["git", "-C", str(linked), "rev-parse", "--absolute-git-dir"], text=True).strip())
    assert (linked_git_dir / "okf-index-ownership.json").is_file()
    assert not (linked / ".vault-meta").exists()

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    empty = root / "wiki" / "topic"
    empty.mkdir(parents=True)
    page = empty / "page.md"
    page.write_text("---\\ntype: note\\n---\\n")
    sync = middleware / "sync.py"
    run(sync, root, "--dir", "topic")
    index = empty / "index.md"
    assert index.exists()
    page.unlink()
    run(sync, root, "--dir", "topic", "--dry-run")
    assert index.exists()
    run(sync, root, "--dir", "topic")
    assert not index.exists()

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    nested = wiki / "nested"
    nested.mkdir(parents=True)
    page = nested / "page.md"
    page.write_text("---\ntype: note\ntitle: Before\n---\n")
    index = nested / "index.md"
    sync_module.sync_directory(wiki, "nested")
    page.write_text("---\ntype: note\ntitle: After\n---\n")
    outside = root / "outside.md"
    outside.write_text("outside sentinel\n")
    real_link = sync_module.os.link
    injected = [False]

    def swap_for_symlink(src, dst, *args, **kwargs):
        if dst == "index.md" and not injected[0]:
            injected[0] = True
            index.symlink_to(outside)
        return real_link(src, dst, *args, **kwargs)

    with patch.object(sync_module.os, "link", swap_for_symlink):
        status, _, detail = sync_module.sync_directory(wiki, "nested")
    assert injected[0], "write-time symlink injection did not execute"
    assert status == "ERROR", detail
    assert outside.read_text() == "outside sentinel\n"
    assert "recover previous index at" in detail

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    nested = wiki / "nested"
    nested.mkdir(parents=True)
    page = nested / "page.md"
    page.write_text("---\ntype: note\ntitle: Before\n---\n")
    sync_module.sync_directory(wiki, "nested")
    index = nested / "index.md"
    original_inode = index.stat().st_ino
    page.write_text("---\ntype: note\ntitle: After\n---\n")
    real_read_index = sync_module._read_index_at
    injected = [False]

    def same_inode_edit(directory_fd, name="index.md"):
        result = real_read_index(directory_fd, name)
        if name == "index.md" and not injected[0]:
            injected[0] = True
            with open(index, "ab") as stream:
                stream.write(b"\\nconcurrent same-inode edit\\n")
        return result

    with patch.object(sync_module, "_read_index_at", same_inode_edit):
        status, _, detail = sync_module.sync_directory(wiki, "nested")
    assert injected[0], "same-inode edit injection did not run"
    assert status == "ERROR", detail
    assert index.stat().st_ino == original_inode
    assert index.read_bytes().endswith(b"\\nconcurrent same-inode edit\\n")

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    nested = wiki / "nested"
    nested.mkdir(parents=True)
    page = nested / "page.md"
    page.write_text("---\ntype: note\n---\n")
    sync_module.sync_directory(wiki, "nested")
    page.unlink()
    index = nested / "index.md"
    user_file = nested / ".user-index.md"
    user_file.write_text("preserve me\n")
    real_rename = sync_module.os.rename

    def swap_before_quarantine(src, dst, *args, **kwargs):
        if src == "index.md":
            index.unlink()
            user_file.rename(index)
        return real_rename(src, dst, *args, **kwargs)

    with patch.object(sync_module.os, "rename", swap_before_quarantine):
        sync_module.sync_directory(wiki, "nested")
    assert index.read_text() == "preserve me\n"

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    nested = wiki / "nested"
    nested.mkdir(parents=True)
    (nested / "page.md").write_text('---\ntype: note\ntitle: "Original"\n---\n')
    sync_module.sync_directory(wiki, "nested")
    index = nested / "index.md"
    (nested / "page.md").write_text('---\ntype: note\ntitle: "Updated"\n---\n')
    real_read = sync_module._read_index_at
    injected = [False]

    def fail_quarantine_read(directory_fd, name="index.md"):
        if name.endswith(".recovery") and not injected[0]:
            injected[0] = True
            raise PermissionError("injected quarantine read failure")
        return real_read(directory_fd, name)

    with patch.object(sync_module, "_read_index_at", fail_quarantine_read):
        status, _, detail = sync_module.sync_directory(wiki, "nested")
    assert injected[0], "quarantine read fault injection did not execute"
    assert status == "ERROR", detail
    assert index.exists() and "Original" in index.read_text()
    assert "could not verify quarantined index" in detail

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    nested = wiki / "nested"
    nested.mkdir(parents=True)
    (nested / "page.md").write_text('---\ntype: note\ntitle: "Original"\n---\n')
    sync_module.sync_directory(wiki, "nested")
    index = nested / "index.md"
    foreign = nested / ".foreign-index.md"
    foreign.write_text("foreign arrival\n")
    real_link = sync_module.os.link
    injected = [False]

    def arrive_before_replace(src, dst, *args, **kwargs):
        if dst == "index.md" and not injected[0]:
            injected[0] = True
            foreign.rename(index)
        return real_link(src, dst, *args, **kwargs)

    (nested / "page.md").write_text('---\ntype: note\ntitle: "Changed"\n---\n')
    with patch.object(sync_module.os, "link", arrive_before_replace):
        status, _, detail = sync_module.sync_directory(wiki, "nested")
    assert injected[0], "replacement race injection did not run"
    assert status == "ERROR", detail
    assert index.read_text() == "foreign arrival\n"
    recovery_name = detail.rsplit("recover previous index at ", 1)[-1]
    recovery = nested / recovery_name
    assert recovery.exists(), "prior generated index was not retained for recovery"
    assert "Original" in recovery.read_text()

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    nested = wiki / "nested"
    nested.mkdir(parents=True)
    (nested / "page.md").write_text('---\ntype: note\ntitle: "Pinned"\n---\n')
    build_content = sync_module.build_index_content
    injected = [False]

    def replace_public_directory(path, is_root, *args, **kwargs):
        if not injected[0]:
            injected[0] = True
            nested.rename(wiki / ".nested-original")
            replacement = wiki / "nested"
            replacement.mkdir()
            (replacement / "foreign.md").write_text(
                '---\ntype: note\ntitle: "FOREIGN SECRET"\n---\n')
        content = build_content(path, is_root, *args, **kwargs)
        assert "Pinned" in content
        assert "FOREIGN SECRET" not in content
        return content

    with patch.object(sync_module, "build_index_content", replace_public_directory):
        status, _, detail = sync_module.sync_directory(wiki, "nested")
    assert injected[0], "directory replacement injection did not run"
    assert status == "ERROR", detail
    original_index = wiki / ".nested-original" / "index.md"
    assert not original_index.exists() or "FOREIGN SECRET" not in original_index.read_text()
    replacement_index = wiki / "nested" / "index.md"
    assert not replacement_index.exists() or "FOREIGN SECRET" not in replacement_index.read_text()

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    weird = wiki / "dir [x]"
    nested = weird / "nested #100%"
    nested.mkdir(parents=True)
    (weird / "note [x].MD").write_text('---\ntype: note\ntitle: "Title [x]"\n---\n')
    (root / "note [x].MD").write_text("loose root decoy\n")
    (weird / "view [x].base").write_text("filters: {}\n")
    (nested / "leaf.md").write_text('---\ntype: note\n---\n')
    content = sync_module.build_index_content(wiki, True)
    assert "[dir \\[x\\]/](./dir%20%5Bx%5D/index.md)" in content
    nested_content = sync_module.build_index_content(weird, False)
    assert "[nested #100%/](./nested%20%23100%25/index.md)" in nested_content
    assert "[Title \\[x\\]](./note%20%5Bx%5D.MD)" in nested_content
    generated_href = "./note%20%5Bx%5D.MD"
    assert (weird / unquote(generated_href[2:])).resolve() == (wiki / "dir [x]" / "note [x].MD").resolve()
    assert "[view \\[x\\]](./view%20%5Bx%5D.base)" in nested_content
    leaf_content = sync_module.build_index_content(nested, False)
    assert "[leaf](./leaf.md)" in leaf_content

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    filenames = ("hash#name.md", "percent%23.md", "bracket[name].md")
    for filename in filenames:
        (wiki / filename).write_text(
            f'---\ntype: note\ntitle: "Title for {filename}"\n---\n'
        )
    source = wiki / "source.md"
    source.write_text(
        "---\ntype: note\n---\n"
        "[valid bundle-root target](/hash%23name.md)\n"
        "[missing](missing%20target.md)\n"
        "[missing fragment](bracket%5Bname%5D.md#not-here)\n"
    )
    run(middleware / "sync.py", root)
    report = json.loads(run(middleware / "lint.py", root).stdout)
    generated_findings = [
        entry for entry in report["dead_links"]
        if entry["source"].endswith("index.md")
    ]
    assert not generated_findings, generated_findings
    assert not report["orphans"], report["orphans"]
    assert not any(entry["target"] == "/hash%23name.md"
                   for entry in report["dead_links"]), report["dead_links"]
    assert {entry["reason"] for entry in report["dead_links"]} >= {
        "target-not-found", "heading-not-found"
    }, report["dead_links"]

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    (wiki / "guides").mkdir(parents=True)
    (wiki / "concepts").mkdir()
    architecture = wiki / "concepts/architecture.md"
    architecture.write_text(
        "---\ntype: note\n---\n# Architecture\n\n"
        "## Ownership Model\n\nFirst ownership section.\n\n"
        "## Ownership Model\n\nRepeated ownership section.\n\n"
        "## Café & Rôles\n\nUnicode heading.\n"
    )
    guide = middleware.parents[1] / "references/markdown-standards.md"
    documented = re.search(r'\*\*Fragment to a heading:\*\* `([^`]+)`', guide.read_text())
    assert documented, "The Markdown guide must retain a tested heading-link example"
    caller = wiki / "guides/caller.md"
    caller.write_text(f"---\ntype: note\n---\n# Caller\n\n{documented.group(1)}\n")
    run(middleware / "sync.py", root)
    report = json.loads(run(middleware / "lint.py", root).stdout)
    assert not report["dead_links"], report["dead_links"]
    assert not report["ambiguous_targets"], report["ambiguous_targets"]

    caller.write_text(caller.read_text() +
        "[exact text](../concepts/architecture.md#Ownership Model)\n"
        "[encoded text](../concepts/architecture.md#Ownership%20Model)\n"
        "[normalized case](../concepts/architecture.md#ownership%20model)\n"
        "[Unicode](../concepts/architecture.md#Caf%C3%A9%20%26%20R%C3%B4les)\n"
        "[slug is not heading text](../concepts/architecture.md#ownership-model)\n"
        "[no numbered duplicate slug](../concepts/architecture.md#ownership-model-1)\n"
    )
    report = json.loads(run(middleware / "lint.py", root).stdout)
    assert {entry["target"] for entry in report["dead_links"]} == {
        "../concepts/architecture.md#ownership-model",
        "../concepts/architecture.md#ownership-model-1",
    }, report["dead_links"]
    assert all(entry["reason"] == "heading-not-found" for entry in report["dead_links"])
    assert not report["ambiguous_targets"], report["ambiguous_targets"]

    architecture.write_text(architecture.read_text() + "\n## ownership-model\n\nLiteral hyphen.\n")
    report = json.loads(run(middleware / "lint.py", root).stdout)
    assert [entry["target"] for entry in report["dead_links"]] == [
        "../concepts/architecture.md#ownership-model-1"
    ], report["dead_links"]

    (wiki / "other").mkdir()
    (wiki / "other/architecture.md").write_text(architecture.read_text())
    caller.write_text(caller.read_text() + "[[architecture#Ownership Model]]\n")
    report = json.loads(run(middleware / "lint.py", root).stdout)
    assert len(report["ambiguous_targets"]) == 1, report["ambiguous_targets"]
    ambiguous = report["ambiguous_targets"][0]
    assert ambiguous["target"] == "architecture#Ownership Model"
    assert ambiguous["candidates"] == ["wiki/concepts/architecture.md", "wiki/other/architecture.md"]
    assert [entry["target"] for entry in report["dead_links"]] == [
        "../concepts/architecture.md#ownership-model-1"
    ], report["dead_links"]

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    topic = wiki / "topic"
    attachment_only = wiki / "attachments"
    topic.mkdir(parents=True)
    attachment_only.mkdir()
    (attachment_only / "image.png").write_bytes(b"attachment")
    page = topic / "page.md"
    page.write_text('---\ntype: note\ntitle: Topic\n---\n')
    (wiki / "root-page.md").write_text('---\ntype: note\ntitle: Root\n---\n')
    sync = middleware / "sync.py"
    run(sync, root)
    root_index = wiki / "index.md"
    assert "[topic/](./topic/index.md)" in root_index.read_text()
    assert "attachments/index.md" not in root_index.read_text()
    page.unlink()
    run(sync, root)
    assert not (topic / "index.md").exists()
    assert "topic/index.md" not in root_index.read_text()

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    topics = root / "wiki" / "topics"
    topics.mkdir(parents=True)
    (topics / "C++ Build (Notes).md").write_text("---\ntype: note\n---\n# Build\n")
    (topics / "plain.md").write_text("---\ntype: note\n---\n# Plain\n")
    (topics / "caller.md").write_text(
        "---\ntype: note\n---\n# Caller\n\n"
        "[C++ Build (Notes)](<C++ Build (Notes).md>)\n"
        "[Titled](<C++ Build (Notes).md> \"t\")\n"
        "[Missing](<Missing (x).md>)\n"
        "[Plain](plain.md)\n"
    )
    run(middleware / "sync.py", root)
    report = json.loads(run(middleware / "lint.py", root).stdout)
    assert [(entry["target"], entry["reason"]) for entry in report["dead_links"]] == [
        ("Missing (x).md", "target-not-found")
    ], report["dead_links"]

# OKF v0.3 dual-read (#100 a): root bundle metadata, timestamps, provenance
# shapes, non-concept pages and log.md. v0.3 strictness applies only when the
# bundle declares okf_version "0.3" in wiki/index.md.
def validate_page(base: Path, version, relative: str, text: str, *flags: str) -> dict:
    """Validate `text` at wiki/<relative> in a bundle that declares `version` (None: no root index)."""
    wiki_dir = base / "wiki"
    wiki_dir.mkdir(parents=True, exist_ok=True)
    root_index = wiki_dir / "index.md"
    if version is None:
        root_index.unlink(missing_ok=True)
    else:
        root_index.write_text(f'---\nokf_version: "{version}"\n---\n')
    target = wiki_dir / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    result = subprocess.run(
        [sys.executable, str(middleware / "validate.py"), str(target), *flags],
        text=True, capture_output=True, check=False)
    assert result.returncode in (0, 1), result.stderr
    return {"code": result.returncode, **json.loads(result.stderr)}


def passes(result: dict) -> bool:
    return result["code"] == 0 and result["valid"] and not result["errors"]


with tempfile.TemporaryDirectory() as temp:
    base = Path(temp) / "vault"
    page_text = "---\ntype: note\n{}\n---\nBody\n"

    # Timestamp matrix. Every value is written both quoted (string) and bare
    # (YAML-native). Offsets and date-only pass everywhere; a naive date-time
    # fails only under 0.3. last_modified and usage_window were unvalidated
    # under 0.2 and stay so.
    shapes = {
        "generated.at": "generated:\n  by: agent\n  at: {v}",
        "verified.at": "verified:\n  - by: \"human:ana\"\n    at: {v}",
        "stale_after": "stale_after: {v}",
        "sources.last_modified": "sources:\n  - resource: https://example.com/a\n    last_modified: {v}",
        "usage_window.from": "usage_window:\n  from: {v}\n  to: 2026-06-30",
        "usage_window.to": "usage_window:\n  from: 2026-06-01\n  to: {v}",
        "sources.usage_window.to": "sources:\n  - resource: https://example.com/a\n    usage_window: {{ from: 2026-06-01, to: {v} }}",
    }
    lenient_under_02 = {"sources.last_modified", "usage_window.from", "usage_window.to",
                        "sources.usage_window.to"}
    good = ["2026-06-30", "2026-06-30T14:00:00Z", "2026-06-30T14:00:00+02:00",
            "2026-06-30T14:00:00.250-05:30"]
    naive = ["2026-06-30T14:00:00", "2026-06-30 14:00:00"]
    for name, shape in shapes.items():
        for value in good:
            for rendered in (value, f'"{value}"'):
                body = page_text.format(shape.format(v=rendered))
                for version in ("0.3", "0.2", None):
                    result = validate_page(base, version, "page.md", body)
                    assert passes(result), (name, rendered, version, result)
        for value in naive:
            for rendered in ((value, f'"{value}"') if "T" in value else (value,)):
                body = page_text.format(shape.format(v=rendered))
                result = validate_page(base, "0.3", "page.md", body)
                assert result["code"] == 1 and not result["valid"], (name, rendered, result)
                assert result["errors"][0]["field"].endswith(name.split(".", 1)[-1].split(".")[-1]), result
                for version in ("0.2", None):
                    result = validate_page(base, version, "page.md", body)
                    assert passes(result), (name, rendered, version, result)
        # RFC 3339 allows lowercase t/z in a quoted string (0.3 only; 0.2 is unchanged).
        for lower in ('"2026-06-30t14:00:00z"', '"2026-06-30t14:00:00+02:00"', '"2026-06-30T14:00:00z"'):
            body = page_text.format(shape.format(v=lower))
            assert passes(validate_page(base, "0.3", "page.md", body)), (name, lower)
            if name not in lenient_under_02:  # unchanged under 0.2: only an uppercase T/Z matches
                assert not passes(validate_page(base, "0.2", "page.md", body)), (name, lower)
        # Impossible calendar values fail under 0.3; the 0.2 pattern check stays as it was.
        for impossible in ('"2026-13-45"', '"2026-02-30T10:00:00Z"', '"2026-06-31"', '"2026-06-30T25:00:00Z"',
                           '"2026-06-30T14:61:00Z"', '"2026-06-30T14:00:00+25:00"', '"2026-02-29"'):
            body = page_text.format(shape.format(v=impossible))
            result = validate_page(base, "0.3", "page.md", body)
            assert result["code"] == 1 and not result["valid"], (name, impossible, result)
            # Under 0.2 the value only has to match the ISO 8601 pattern, as on main.
            for version in ("0.2", None):
                result = validate_page(base, version, "page.md", body)
                assert passes(result), (name, impossible, version, result)
        assert passes(validate_page(base, "0.3", "page.md", page_text.format(shape.format(v='"2028-02-29"'))))
        junk = page_text.format(shape.format(v='"yesterday"'))
        assert not passes(validate_page(base, "0.3", "page.md", junk)), name
        if name not in lenient_under_02:
            assert not passes(validate_page(base, "0.2", "page.md", junk)), name
    # Under 0.3 a blank or null timestamp is the same as an absent key (§5.5, §11.2);
    # `verified.at` stays required. Under 0.2 `null` still fails, as before.
    for blank_shape in ("stale_after: {v}", "generated:\n  by: agent\n  at: {v}",
                        "sources:\n  - resource: https://example.com/a\n    last_modified: {v}",
                        "usage_window:\n  from: {v}\n  to: {v}"):
        for blank in ('""', "null", "~", ""):
            body = page_text.format(blank_shape.format(v=blank))
            assert passes(validate_page(base, "0.3", "page.md", body)), (blank_shape, blank)
    assert not passes(validate_page(base, "0.3", "page.md", page_text.format('verified:\n  - by: ana\n    at: ""')))
    assert not passes(validate_page(base, "0.2", "page.md", page_text.format("stale_after: null")))
    # Extension keys such as last_updated are unaffected by the stricter rule.
    ext = page_text.format("last_updated: 2026-06-30T14:00:00\ntimestamp: 2026-06-30T14:00:00")
    assert passes(validate_page(base, "0.3", "page.md", ext))
    # A non-mapping usage_window is a v0.3 shape error only.
    window = page_text.format("usage_window: yesterday")
    assert not passes(validate_page(base, "0.3", "page.md", window))
    assert passes(validate_page(base, "0.2", "page.md", window))

    # sources[] need `resource` and verified entries need by + at, under 0.3 only.
    id_only = page_text.format("sources:\n  - id: ga4")
    assert not passes(validate_page(base, "0.3", "page.md", id_only))
    assert passes(validate_page(base, "0.2", "page.md", id_only))
    assert passes(validate_page(base, "0.3", "page.md",
                                page_text.format("sources:\n  - id: ga4\n    resource: https://example.com")))
    # Legacy string and scalar sources keep validating under 0.2 and fail under
    # 0.3 with a message that names the okf-upgrade migration.
    for legacy in ("sources:\n  - '[a](./a.md)'", "sources: '[a](./a.md)'", "sources:\n  - 5",
                   "sources:\n  - resource: https://example.com\n  - plain string"):
        text = page_text.format(legacy)
        result = validate_page(base, "0.3", "page.md", text)
        assert result["code"] == 1 and not result["valid"], (legacy, result)
        assert all("okf-upgrade" in error["message"] for error in result["errors"]), result
        assert result["errors"][0]["field"].startswith("sources"), result
        if "5" not in legacy:  # a bare integer entry was never valid under 0.2
            for version in ("0.2", None):
                assert passes(validate_page(base, version, "page.md", text)), (legacy, version)
    for verified in ("verified:\n  - by: \"human:ana\"", "verified:\n  - at: 2026-06-30T00:00:00Z",
                     "verified: { by: \"human:ana\" }", "verified:\n  - by: \"human:ana\"\n    at:"):
        text = page_text.format(verified)
        result = validate_page(base, "0.3", "page.md", text)
        assert not passes(result), verified
        assert passes(validate_page(base, "0.2", "page.md", text)) or "at:" in verified, verified
    assert passes(validate_page(base, "0.3", "page.md", page_text.format(
        "verified:\n  - { by: \"human:ana\", at: 2026-06-30T00:00:00Z }")))
    assert passes(validate_page(base, "0.3", "page.md", page_text.format(
        "verified: { by: \"human:ana\", at: \"2026-06-30\" }")))

    # superseded_by is a string path; its type is checked only under 0.3.
    sup = page_text.format("status: deprecated\nsuperseded_by: /new/page.md")
    assert passes(validate_page(base, "0.3", "page.md", sup))
    assert passes(validate_page(base, "0.2", "page.md", sup))
    sup_list = page_text.format("superseded_by: [a.md, b.md]")
    assert not passes(validate_page(base, "0.3", "page.md", sup_list))
    assert passes(validate_page(base, "0.2", "page.md", sup_list))

    # Unknown keys, including nested ones in the defined mappings, are never rejected (§4.1).
    nested = page_text.format(
        "x-acme-owner: ops\n"
        "generated: { by: agent, at: \"2026-06-30T14:00:00Z\", x-run: 7 }\n"
        "verified:\n  - { by: \"human:ana\", at: \"2026-06-30T14:00:00Z\", x-note: ok }\n"
        "sources:\n  - { resource: https://example.com, x-weight: 3, extra: { deep: [1, 2] } }\n"
        "executor: { resource: /run.md, receipt: [job_id], x-cost: low }\n"
        "attester: { resource: /check.py, x-mode: strict }\n")
    for version in ("0.3", "0.2", None):
        assert passes(validate_page(base, version, "page.md", nested)), version

    # Bundle metadata in the root index (§8.1): title, description, license and
    # extension keys, with their types checked; the version must be known.
    root_index = base / "wiki" / "index.md"
    for text, ok in (
        ('---\nokf_version: "0.3"\ntitle: Acme\ndescription: One line.\nlicense: CC-BY-4.0\nx-acme-owner: ops\n---\n', True),
        ('---\nokf_version: "0.2"\ntitle: Acme\nlicense: ./LICENSE.md\n---\n', True),
        ('---\ntitle: Acme\n---\n', True),
        ('---\nokf_version: "0.3"\n---\n', True),
        ('---\nokf_version: "0.4"\n---\n', False),
        ('---\nokf_version: 0.3\n---\n', False),
        ('---\nokf_version: "0.3"\ntitle: [a]\n---\n', False),
        ('---\nokf_version: "0.3"\nlicense: 5\n---\n', False),
    ):
        root_index.write_text(text)
        result = subprocess.run([sys.executable, str(middleware / "validate.py"), str(root_index)],
                                text=True, capture_output=True, check=False)
        assert (result.returncode == 0) is ok, (text, result.stderr)
    sub_index = base / "wiki" / "sub" / "index.md"
    sub_index.parent.mkdir()
    sub_index.write_text('---\ntitle: Sub\n---\n')
    run(middleware / "validate.py", sub_index, ok=False)

    # Non-concept .md files (§3.2): README.md/AGENTS.md warn for pages already in
    # the bundle (--existing) but the write path still refuses them.
    for relative, text in (("README.md", "# Readme\n"), ("AGENTS.md", "---\ntitle: Agents\n---\nRules\n"),
                           ("docs/SKILL.md", "---\ntype: ''\n---\nSkill\n")):
        for version in ("0.3", "0.2", None):
            written = validate_page(base, version, relative, text)
            assert written["code"] == 1 and not written["valid"], (relative, version, written)
            existing = validate_page(base, version, relative, text, "--existing")
            assert passes(existing) and len(existing["warnings"]) == 1, (relative, version, existing)
            assert "not a concept" in existing["warnings"][0]["message"], existing
    # --existing never hides a real error, and a concept raises no warning.
    broken = validate_page(base, "0.3", "page.md", "---\ntitle: no type\nstale_after: yesterday\n---\n", "--existing")
    assert broken["code"] == 1 and broken["errors"] and broken["warnings"], broken
    concept = validate_page(base, "0.3", "page.md", "---\ntype: note\n---\n", "--existing")
    assert passes(concept) and concept["warnings"] == [], concept
    bad_type = validate_page(base, "0.3", "page.md", "---\ntype: 5\n---\n", "--existing")
    assert bad_type["code"] == 1, bad_type

    # log.md has no frontmatter at any level, in any case (§9).
    for relative in ("log.md", "sub/log.md", "sub/Log.MD"):
        for version in ("0.3", "0.2", None):
            for frontmatter in ("---\ntype: note\n---\n# Directory Update Log\n",
                                '---\nokf_version: "0.2"\n---\n# Directory Update Log\n',
                                "---\n---\n# Directory Update Log\n"):
                result = validate_page(base, version, relative, frontmatter)
                assert result["code"] == 1 and not result["valid"], (relative, version, frontmatter, result)
                assert "no frontmatter" in result["errors"][0]["message"], result
            clean = validate_page(base, version, relative, "# Directory Update Log\n\n## 2026-06-30\n* **Update**: x\n")
            assert passes(clean), (relative, version, clean)

    # The bundle version also comes from --wiki, for drafts that live in a temp file.
    validate_page(base, "0.3", "page.md", page_text.format(""))
    draft = Path(temp) / "draft.md"
    draft.write_text(page_text.format("stale_after: 2026-06-30T14:00:00"))
    run(middleware / "validate.py", draft)
    run(middleware / "validate.py", draft, "--wiki", base / "wiki", ok=False)

# A nested folder named `wiki` is a subdirectory, never the bundle root: the
# version comes from the outermost wiki/ with a root index.md, or from --wiki.
with tempfile.TemporaryDirectory() as temp:
    base = Path(temp) / "vault"
    naive_text = "---\ntype: note\nstale_after: 2026-06-30T14:00:00\n---\nBody\n"
    for relative in ("p.md", "sub/wiki/p.md", "tools/wiki/deeper/wiki/p.md", "Wiki/WIKI/p.md"):
        for version, expect_ok in (("0.3", False), ("0.2", True), (None, True)):
            for flags in ((), ("--wiki", str(base / "wiki"))):
                result = validate_page(base, version, relative, naive_text, *flags)
                assert passes(result) is expect_ok, (relative, version, flags, result)
    # An inner wiki/ with its own index.md does not take over from the outer bundle.
    inner = base / "wiki" / "sub" / "wiki"
    validate_page(base, "0.3", "sub/wiki/index.md", "---\ntitle: Inner\n---\n")
    inner_result = subprocess.run([sys.executable, str(middleware / "validate.py"), str(inner / "p.md")],
                                  text=True, capture_output=True, check=False)
    assert inner_result.returncode == 1, inner_result.stderr
    # Under 0.3 an index.md in a nested wiki folder is a subdirectory index (no frontmatter);
    # under 0.2 it validates exactly as before.
    for version, expect_ok in (("0.3", False), ("0.2", True)):
        result = validate_page(base, version, "sub/wiki/index.md", "---\ntitle: Inner\n---\n")
        assert passes(result) is expect_ok, (version, result)
    # The same holds for a folder that merely contains a `wiki` subfolder.
    (base / "wiki" / "tools" / "wiki").mkdir(parents=True, exist_ok=True)
    for version, expect_ok in (("0.3", False), ("0.2", True)):
        result = validate_page(base, version, "tools/index.md", "---\ntitle: Tools\n---\n")
        assert passes(result) is expect_ok, (version, result)
    assert passes(validate_page(base, "0.3", "index.md", '---\nokf_version: "0.3"\ntitle: Root\n---\n'))

# Root index frontmatter is kept byte for byte across regeneration (§8.1); it is
# created only when absent, and subdirectory indexes stay frontmatter-less.
# Sync only replaces an index whose bytes are committed, so the vault is a Git
# repository and each hand-written root index is committed first.
def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    (wiki / "topic").mkdir(parents=True)
    (wiki / "page.md").write_text("---\ntype: note\ntitle: One\n---\n")
    (wiki / "topic" / "inner.md").write_text("---\ntype: note\ntitle: Inner\n---\n")
    sync = middleware / "sync.py"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    git(root, "config", "user.name", "test")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "core.autocrlf", "false")  # the CRLF block below must commit unchanged
    run(sync, root)
    root_index = wiki / "index.md"
    generated_marker = "<!-- Generated by OKF middleware; do not edit. -->"
    assert root_index.read_text().startswith(f'---\nokf_version: "0.3"\n---\n\n{generated_marker}')
    assert not (wiki / "topic" / "index.md").read_text().startswith("---")
    text = root_index.read_text()
    body = text[text.index(generated_marker):]
    custom_blocks = [
        '---\n# bundle metadata\nokf_version: \'0.3\'\ntitle:   "Acme: retail"   # trailing\n'
        'description: >-\n  folded\n  text\nlicense: CC-BY-4.0\nx-acme-owner: \'team "a"\'\n---\n',
        '---\r\nokf_version: "0.3"\r\ntitle: Windows\r\n---\r\n',
        '\ufeff---\nkey-without-version: 1\n---\n',
        '---\nokf_version: "0.3"\n...\n',
        # A bundle that still declares 0.2 is never bumped implicitly (only `okf-upgrade --steps version` does).
        '---\nokf_version: "0.2"\n---\n',
        '---\nokf_version: \'0.2\'  # not yet upgraded\ntitle: Old\n---\n',
    ]
    for number, block in enumerate(custom_blocks):
        root_index.write_bytes((block + "\n" + body).encode("utf-8"))
        (wiki / f"added-{number}.md").write_text("---\ntype: note\n---\n")
        git(root, "add", "wiki")
        git(root, "commit", "-qm", f"owner edits root metadata {number}")
        run(sync, root)
        first = root_index.read_bytes()
        assert first.startswith(block.encode("utf-8") + b"\n" + generated_marker.encode()), (block, first[:200])
        assert f"added-{number}.md".encode() in first
        run(sync, root)
        assert root_index.read_bytes() == first, "repeat sync must not change the root index"
        assert not (wiki / "topic" / "index.md").read_text().startswith("---")
        assert (wiki / "topic" / "index.md").read_text().startswith(generated_marker)

    # Metadata of an otherwise empty wiki is never dropped with the generated index.
    empty = Path(temp) / "empty"
    (empty / "wiki").mkdir(parents=True)
    (empty / "wiki" / "index.md").write_bytes((custom_blocks[0] + "\n" + body).encode("utf-8"))
    subprocess.run(["git", "init", "-q", str(empty)], check=True)
    git(empty, "config", "user.name", "test")
    git(empty, "config", "user.email", "test@example.invalid")
    git(empty, "config", "core.autocrlf", "false")
    git(empty, "add", "wiki")
    git(empty, "commit", "-qm", "metadata only")
    # Every page is gone: the preserved block stays byte for byte and the listing is emptied.
    (empty / "wiki" / "p.md").write_text("---\ntype: note\n---\n")
    run(sync, empty)
    listed = (empty / "wiki" / "index.md").read_bytes()
    assert b"p.md" in listed, listed
    (empty / "wiki" / "p.md").unlink()
    result = run(sync, empty)
    emptied = (empty / "wiki" / "index.md").read_bytes()
    assert emptied == (custom_blocks[0] + "\n" + generated_marker + "\n").encode("utf-8"), (emptied, result.stdout)
    assert b"p.md" not in emptied and b"# Files" not in emptied
    run(sync, empty)
    assert (empty / "wiki" / "index.md").read_bytes() == emptied, "repeat sync must not change the emptied root index"
    # A generated root index with no frontmatter gets the seeded block.
    (empty / "wiki" / "index.md").write_text(body)
    (empty / "wiki" / "p.md").write_text("---\ntype: note\n---\n")
    git(empty, "add", "wiki")
    git(empty, "commit", "-qm", "no frontmatter")
    run(sync, empty)
    assert (empty / "wiki" / "index.md").read_text().startswith('---\nokf_version: "0.3"\n---\n\n')

# OKF v0.3 path fields and status vocabulary in lint (#100 b). A bare path
# resolves from the page's directory under 0.3; under 0.2 or no declaration the
# §12.1 bundle-root fallback applies and is reported, not failed.
with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    for directory in ("sub", "tables"):
        (wiki / directory).mkdir(parents=True)
    (root / ".raw/agent-captures").mkdir(parents=True)
    (wiki / "tables/customers.md").write_text("---\ntype: table\nstatus: stable\n---\nBody\n")
    (wiki / "sub/local.md").write_text("---\ntype: note\nstatus: draft\n---\nBody\n")
    (wiki / "sub/page.md").write_text(
        "---\ntype: note\nstatus: active\n"
        "resource: tables/customers.md\n"          # bare, resolves only from the bundle root
        "superseded_by: /tables/customers.md\n"    # rooted, resolves everywhere
        "computation: ./local.md\n"                # relative, resolves from the page directory
        "executor:\n  resource: missing/run.md\n"  # resolves nowhere
        "attester:\n  resource: https://example.org/check.py\n"
        "sources:\n"
        "  - id: capture\n    resource: .raw/agent-captures/0123abcd\n"
        "  - id: scope\n    resource: all queries in BigQuery project X\n"
        "  - id: word\n    resource: BigQuery\n"
        "  - id: rel\n    resource: ../tables/customers.md\n"
        "  - id: outside\n    resource: ../../elsewhere.md\n"
        "---\nBody\n"
    )
    (wiki / "sub/legacy.md").write_text(
        "---\ntype: note\nstatus: active\nsources:\n  - '[x](./local.md)'\n---\nBody\n")
    (wiki / "sub/historic.md").write_text("---\ntype: note\nstatus: historical\n---\nBody\n")
    (wiki / "sub/blank.md").write_text("---\ntype: note\nstatus:\n---\nBody\n")

    def lint_report(version, target=root):
        if version is None:
            (wiki / "index.md").unlink(missing_ok=True)
        else:
            (wiki / "index.md").write_text(f'---\nokf_version: "{version}"\n---\n')
        return json.loads(run(middleware / "lint.py", target).stdout)

    def path_entries(report, key):
        return [(entry["field"], entry["target"]) for entry in report[key] if entry.get("field")]

    for version in ("0.2", None):
        report = lint_report(version)
        assert path_entries(report, "fallback_only_paths") == [("resource", "tables/customers.md")], (version, report)
        assert report["fallback_only_paths"][0]["resolved_path"] == "wiki/tables/customers.md"
        assert report["fallback_only_paths"][0]["line"] == 4, report["fallback_only_paths"]
        # Dual-read: a path that resolves nowhere is not reported under 0.2, and neither
        # are URIs, dot-paths (capture references), scope descriptors or outside paths.
        assert not path_entries(report, "dead_links"), (version, report["dead_links"])
        # Resolved path fields are graph edges: the target and the local page are not orphans.
        assert "wiki/tables/customers.md" not in {entry["path"] for entry in report["orphans"]}
        assert "wiki/sub/local.md" not in {entry["path"] for entry in report["orphans"]}

    report = lint_report("0.3")
    assert not report["fallback_only_paths"], report["fallback_only_paths"]
    broken = path_entries(report, "dead_links")
    assert broken == [("resource", "tables/customers.md"), ("executor.resource", "missing/run.md")], broken
    assert {entry["syntax"] for entry in report["dead_links"]} == {"path-field"}
    assert "wiki/tables/customers.md" not in {entry["path"] for entry in report["orphans"]}

    # Status vocabulary: a warning with one entry per page (like every other category), so
    # `category_counts` and `warnings_found` count pages; pages without a value or with an
    # in-vocabulary value are not listed; it never counts as an issue.
    assert report["status_out_of_vocabulary"] == [
        {"source": "wiki/sub/historic.md", "line": 3, "status": "historical"},
        {"source": "wiki/sub/legacy.md", "line": 3, "status": "active"},
        {"source": "wiki/sub/page.md", "line": 3, "status": "active"},
    ], report["status_out_of_vocabulary"]
    assert report["summary"]["warnings_found"] == 3
    counts = report["summary"]["category_counts"]
    assert counts["status_out_of_vocabulary"] == 3 and counts["fallback_only_paths"] == 0
    assert report["summary"]["issues_found"] == sum(
        count for name, count in counts.items() if not name.endswith(("_vocabulary", "_only_paths")))
    markdown = run(middleware / "lint.py", root, "--format", "markdown").stdout
    # Only the Markdown report groups by value.
    assert "## Status Outside Vocabulary" in markdown and "`active`: 2 page(s)" in markdown
    assert "`historical`: 1 page(s)" in markdown and "- Warnings found: 3" in markdown

    # The same findings when lint is pointed at the wiki directory itself.
    inside = lint_report("0.2", wiki)
    assert path_entries(inside, "fallback_only_paths") == [("resource", "tables/customers.md")], inside
    assert not path_entries(inside, "dead_links")
    assert {entry["status"] for entry in inside["status_out_of_vocabulary"]} == {"active", "historical"}

    # Every page is listed in JSON (no sample cap), however many share a value.
    for number in range(12):
        (wiki / f"sub/many{number:02d}.md").write_text("---\ntype: note\nstatus: active\n---\nBody\n")
    many = lint_report("0.3")
    assert len(many["status_out_of_vocabulary"]) == 15, len(many["status_out_of_vocabulary"])
    assert many["summary"]["category_counts"]["status_out_of_vocabulary"] == 15
    assert many["summary"]["warnings_found"] == 15

# Resolution comes before the scope-descriptor check (OKF §6.2): a real path with a space
# is an edge, only an unresolved `sources[].resource` can be a descriptor, and a directory
# resolves (§6.1). A top-level `resource` is a path, never a descriptor.
with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    wiki = root / "wiki"
    for directory in ("sources", "sub"):
        (wiki / directory).mkdir(parents=True)
    (wiki / "sources/My Source.md").write_text("---\ntype: source\n---\nBody\n")
    (wiki / "sources/Root Only.md").write_text("---\ntype: source\n---\nBody\n")
    (wiki / "sub/page.md").write_text(
        "---\ntype: note\n"
        "resource: all queries here\n"
        "sources:\n"
        "  - id: spaced\n    resource: ../sources/My Source.md\n"
        "  - id: encoded\n    resource: ../sources/My%20Source.md\n"
        "  - id: root-only\n    resource: sources/Root Only.md\n"
        "  - id: scope\n    resource: all queries in BigQuery project X\n"
        "  - id: word\n    resource: BigQuery\n"
        "  - id: directory\n    resource: ../sources\n"
        "---\nBody\n"
    )

    def spaced_report(version):
        (wiki / "index.md").write_text(f'---\nokf_version: "{version}"\n---\n')
        return json.loads(run(middleware / "lint.py", root).stdout)

    report = spaced_report("0.2")
    assert path_entries(report, "fallback_only_paths") == [("sources[2].resource", "sources/Root Only.md")], report["fallback_only_paths"]
    assert not path_entries(report, "dead_links"), report["dead_links"]
    assert "wiki/sources/My Source.md" not in {entry["path"] for entry in report["orphans"]}
    assert "wiki/sources/Root Only.md" not in {entry["path"] for entry in report["orphans"]}
    report = spaced_report("0.3")
    assert not report["fallback_only_paths"]
    # The root-only value no longer resolves under 0.3, and an unresolved `sources[].resource`
    # with a space is a descriptor; the top-level `resource` never is.
    assert path_entries(report, "dead_links") == [("resource", "all queries here")], report["dead_links"]
    assert "wiki/sources/My Source.md" not in {entry["path"] for entry in report["orphans"]}

print("wiki middleware boundary regressions PASS")
