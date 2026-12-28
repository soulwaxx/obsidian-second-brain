#!/usr/bin/env python3
"""Check pre-merge CI, trusted-source publishing, metadata, and tool maintenance."""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import yaml

root = Path(__file__).resolve().parent.parent
workflows = {
    file.stem: yaml.load(file.read_text(), Loader=yaml.BaseLoader)
    for file in (root / '.github/workflows').glob('*.yml')
}
checks, release, metadata = (workflows[name] for name in ('test', 'release', 'pr-title'))
for workflow in workflows.values():
    assert workflow['permissions'] == {'contents': 'read'}
    assert 'pull_request_target' not in workflow['on']
    for job in workflow['jobs'].values():
        assert 0 < int(job['timeout-minutes']) <= 30
        assert 'continue-on-error' not in job
        for step in job['steps']:
            assert 'continue-on-error' not in step
            if 'uses' in step:
                assert re.fullmatch(r'[\w-]+/[\w-]+@[0-9a-f]{40}', step['uses']), step['uses']
            if step.get('uses', '').startswith('actions/checkout@'):
                assert step['with']['persist-credentials'] == 'false'
            if step.get('uses', '').startswith('actions/setup-node@'):
                assert step['with']['package-manager-cache'] == 'false'
                assert step['with']['check-latest'] == 'true'
            if step.get('uses', '').startswith('actions/setup-python@'):
                assert step['with']['check-latest'] == 'true'

assert checks['name'] == 'CI'
assert 'push' not in checks['on']
assert set(checks['on']['pull_request']['types']) == {
    'opened', 'synchronize', 'reopened', 'ready_for_review', 'converted_to_draft',
}
assert {'merge_group', 'workflow_dispatch'} <= checks['on'].keys()
assert checks['concurrency']['cancel-in-progress'] == 'true'
assert set(checks['jobs']) == {'linux', 'macos', 'ci'}
linux, macos = checks['jobs']['linux'], checks['jobs']['macos']
assert macos['steps'] == linux['steps'], 'Linux and macOS run the same required checks'
assert macos['if'] == linux['if'] == "github.event_name != 'pull_request' || !github.event.pull_request.draft"
matrix = linux['strategy']['matrix']
assert set(matrix) == {'shard'}
assert macos['strategy']['matrix'] == matrix
# A queued macOS job is cancelled after 15 minutes, so the shards must not wait for each other's runner.
assert macos['strategy']['max-parallel'] == '1'
# A manual run must not cancel or replace PR evidence.
assert "${{ github.event_name }}" in checks['concurrency']['group']
assert (linux['runs-on'], macos['runs-on']) == ('ubuntu-latest', 'macos-latest')
ci_python = next(step for step in linux['steps'] if step.get('uses', '').startswith('actions/setup-python@'))
python_version = ci_python['with']['python-version']
assert python_version == '3.14', 'Keep testing the minimum supported Python version'
assert linux['steps'][0]['with']['ref'] == '${{ github.sha }}'
commands = '\n'.join(step.get('run', '') for step in linux['steps'])
total = len(matrix['shard'])
assert matrix['shard'] == [str(index + 1) for index in range(total)]
shard_command = f'node tests/run-shard.mjs ${{{{ matrix.shard }}}}/{total}'
assert shard_command in commands
# The test steps have no condition, so no platform or shard can skip them silently.
assert 'if' not in next(step for step in linux['steps'] if step.get('run') == shard_command)
# Every entry of `npm test` and the packed-runtime checks run in exactly one shard.
shards = json.loads(subprocess.run(['node', '--input-type=module', '-e', f'''
import {{ entries, shard }} from "./tests/run-shard.mjs";
console.log(JSON.stringify(Array.from({{ length: {total} }}, (_, i) => shard(entries(), i + 1, {total}))));
'''], cwd=root, check=True, capture_output=True, text=True).stdout)
scripts = json.loads((root / 'package.json').read_text())['scripts']
expected = ['npm run test:package', *scripts['test'].split(' && ')]
assert len(expected) == len(set(expected)), 'a required test is listed twice'
assert not re.search(r'[;|\n]|(?<!&)&(?!&)', scripts['test']), 'npm test must stay a plain && list'
assert sorted(entry for part in shards for entry in part) == sorted(expected)
for arguments in ([], ['0/2'], ['3/2'], ['1/0'], ['1/2', 'extra']):
    refused = subprocess.run(['node', 'tests/run-shard.mjs', *arguments], cwd=root, capture_output=True)
    assert refused.returncode == 2
# The local container runs the same checks with the tool versions of this workflow.
container = (root / 'tests/container.sh').read_text()
for command in ('npm run release:check', 'npm run test:release', 'npm test', 'npm run test:package',
                'npm run test:pi-runtime -- --require-runtime', 'node tests/claude-effort-contract.mjs',
                'claude plugin validate .', 'bash tests/install-smoke.sh', 'shellcheck tests/install-smoke.sh'):
    assert command in container, command
for arguments in ([''], ['3.14', ''], ['--help']):
    refused = subprocess.run(['bash', 'tests/container.sh', *arguments], cwd=root, capture_output=True,
                             env={**os.environ, 'CONTAINER_ENGINE': 'true'})
    assert refused.returncode == 2, 'a run without a valid Python version must not report success'
versions = subprocess.run(['bash', 'tests/container.sh', '--versions'], cwd=root, check=True,
                          capture_output=True, text=True).stdout.split()
step_env = {key: value for step in linux['steps'] for key, value in step.get('env', {}).items()}
ci_node = next(step for step in linux['steps'] if step.get('uses', '').startswith('actions/setup-node@'))
assert versions[:-1] == [f"NODE_VERSION={ci_node['with']['node-version']}",
                    *(f'{name}={step_env[name]}' for name in ('NPM_VERSION', 'PI_VERSION', 'CLAUDE_VERSION')),
                    f'PYTHON_VERSION={python_version}']
newest = versions[-1].removeprefix('PYTHON_VERSION=')
assert tuple(map(int, newest.split('.'))) >= (3, 15), 'the container covers the newest Python version'
for command in ('npm run release:check', 'npm run test:release',
                'claude plugin validate .', 'bash tests/install-smoke.sh',
                'shellcheck tests/install-smoke.sh', 'sha256sum --check --ignore-missing'):
    assert command in commands

mac_prerequisites = next(step for step in linux['steps']
                         if step.get('name') == 'Install system prerequisites (macOS)')
with tempfile.TemporaryDirectory() as temporary:
    work = Path(temporary)
    brew = work / 'brew'
    brew.write_text('''#!/bin/bash
if [ "$1" = list ]; then
  [ "$3" != "$MISSING_FORMULA" ]
else
  printf '%s\\n' "$2" >> "$INSTALL_LOG"
  [ "$FAIL_INSTALL" != 1 ]
fi
''')
    brew.chmod(0o755)
    for missing, fail, expected in (('', '0', ''), ('shellcheck', '0', 'shellcheck\n'),
                                    ('jq', '1', 'jq\n')):
        log = work / 'installed'
        log.write_text('')
        result = subprocess.run(['bash', '-eo', 'pipefail', '-c', mac_prerequisites['run']],
                                env={**os.environ, 'PATH': f'{work}:{os.environ["PATH"]}',
                                     'MISSING_FORMULA': missing, 'FAIL_INSTALL': fail,
                                     'INSTALL_LOG': str(log)})
        assert (result.returncode == 0) == (fail == '0')
        assert log.read_text() == expected

# Metadata edits never restart the expensive matrix or cancel its evidence run.
assert set(metadata['on']['pull_request']['types']) == {'opened', 'synchronize', 'reopened', 'edited'}
assert metadata['concurrency']['group'] != checks['concurrency']['group']
title = metadata['jobs']['title']
assert title['name'] == 'PR title passed'
assert len(title['steps']) == 1
step = title['steps'][0]
assert step['env'] == {'PR_TITLE': '${{ github.event.pull_request.title }}'}
for value, succeeds in (
    ('feat: add retrieval', True), ('fix(wiki): correct paths', True),
    ('feat!: change format', True), ('ci: update actions', True),
    ('fix: prevent [skip ci] here', False), ('fix: [SKIP CI] here', False),
    ('docs: prefix [skip release] suffix', False), ('feat: [SkIp ReLeAsE]', False),
    ('feat!: migrate protocol [skip  release]', False), ('feat!: migrate protocol [release skip]', False),
    ('feat!: migrate protocol [release\tskip]', False), ('fix: [ci skip]', False),
    ('fix: [skip actions]', False), ('fix: [actions skip]', False), ('fix: [no ci]', False),
    ('fix([skip ci]): title', False), ('fix: skip ci without brackets', True),
    ('unstructured title', False), ('fix: ', False), ('$(touch injected)', False),
):
    result = subprocess.run(['bash', '-eo', 'pipefail', '-c', step['run']],
                            env={**os.environ, 'PR_TITLE': value}, capture_output=True, text=True)
    assert (result.returncode == 0) == succeeds

gate = checks['jobs']['ci']
assert gate['name'] == "${{ github.event_name == 'workflow_dispatch' && 'Manual platform checks' || 'CI passed' }}"
assert gate['if'] == 'always()'
assert gate['needs'] == ['linux', 'macos']
assert gate['steps'][0]['env'] == {'LINUX_RESULT': '${{ needs.linux.result }}', 'MACOS_RESULT': '${{ needs.macos.result }}'}
results = ('success', 'failure', 'skipped', 'cancelled')
for linux_result, macos_result in ((a, b) for a in results for b in results):
    checked = subprocess.run(['bash', '-eo', 'pipefail', '-c', gate['steps'][0]['run']],
                             env={**os.environ, 'LINUX_RESULT': linux_result, 'MACOS_RESULT': macos_result})
    assert (checked.returncode == 0) == (linux_result == macos_result == 'success')
# A skipped draft matrix cannot certify a source tree. No later evidence
# step may bypass the failed gate with its own status-check function.
record = next(step for step in gate['steps'] if 'release-source.mjs record' in step.get('run', ''))
assert record['if'] == "github.event_name == 'pull_request'"
assert record['env'] == {
    'PR_NUMBER': '${{ github.event.pull_request.number }}',
    'PR_HEAD_SHA': '${{ github.event.pull_request.head.sha }}',
    'PR_BASE_SHA': '${{ github.event.pull_request.base.sha }}',
}
artifact = gate['steps'][-1]
assert artifact['uses'].startswith('actions/upload-artifact@')
assert artifact['with']['name'] == 'verified-source-${{ github.run_attempt }}'
assert artifact['with']['if-no-files-found'] == 'error'
assert artifact['if'] == "github.event_name == 'pull_request'"

assert release['on']['push'] == {'branches': ['main']}
assert 'workflow_run' not in release['on']
assert release['concurrency']['cancel-in-progress'] == 'false'
verify = release['jobs']['verify']
assert verify['if'] == "github.repository == 'soulwaxx/obsidian-second-brain' && github.ref == 'refs/heads/main'"
assert release['on']['workflow_dispatch']['inputs']['tag'] == {
    'description': 'Recover missing outputs for an existing stable vX.Y.Z tag',
    'required': 'true', 'type': 'string',
}
assert verify['permissions'] == {'contents': 'read', 'actions': 'read', 'pull-requests': 'read'}
assert 'release-source.mjs verify' in verify['steps'][-1]['run']
assert set(release['jobs']) == {'verify', 'prepare', 'reserve_tag', 'publish', 'github_release'}
prepare, reserve, publisher, finish = (release['jobs'][name] for name in ('prepare', 'reserve_tag', 'publish', 'github_release'))
assert prepare['needs'] == ['verify']
for workflow in (checks, release):
    assert workflow['env']['PIP_DISABLE_PIP_VERSION_CHECK'] == '1'
for client_job in (linux, prepare):
    cli = next(step for step in client_job['steps'] if 'CLAUDE_VERSION' in step.get('env', {}))
    assert tuple(map(int, cli['env']['CLAUDE_VERSION'].split('.'))) >= (2, 1, 308)
    assert tuple(map(int, cli['env']['PI_VERSION'].split('.'))) >= (1, 4, 0)
    assert '--strict-allow-scripts' in cli['run']
    allowed = re.search(r'--allow-scripts=([^\s]+)', cli['run']).group(1).split(',')
    assert set(allowed) == {'@anthropic-ai/claude-code', '@google/genai', 'protobufjs'}
    assert '--dangerously-allow-all-scripts' not in cli['run']
    npm = next(step for step in client_job['steps'] if 'npm install --global "npm@$NPM_VERSION"' in step.get('run', ''))
    assert '--ignore-scripts' in npm['run']
    assert client_job['steps'].index(npm) < client_job['steps'].index(cli)
assert next(step['env']['NPM_VERSION'] for step in linux['steps']
            if 'NPM_VERSION' in step.get('env', {})) == release['env']['NPM_VERSION']
assert tuple(map(int, release['env']['NPM_VERSION'].split('.'))) >= (12, 2, 0)
ci_steps = linux['steps']
cli_index = next(index for index, step in enumerate(ci_steps) if 'CLAUDE_VERSION' in step.get('env', {}))
for command in ('npm run test:pi-runtime -- --require-runtime', 'node tests/claude-effort-contract.mjs'):
    assert any(command in step.get('run', '') for step in ci_steps[cli_index + 1:])

assert prepare['permissions'] == {'contents': 'read', 'pull-requests': 'read'}
orchestration, candidate = prepare['steps'][:2]
assert orchestration['with']['ref'] == '${{ github.sha }}'
assert orchestration['with']['path'] == 'orchestration'
assert candidate['with']['ref'] == '${{ needs.verify.outputs.source_sha }}'
assert candidate['with']['path'] == 'candidate'
assert candidate['with']['fetch-depth'] == '0'
python = next(step for step in prepare['steps'] if step.get('uses', '').startswith('actions/setup-python@'))
assert python['with']['python-version'] == python_version, 'Release uses the Python version that CI tested'
prerequisites = next(step for step in prepare['steps'] if step.get('name') == 'Install artifact-check prerequisites')
assert 'apt-get install -y jq' in prerequisites['run']
assert 'pip install --requirement .github/requirements-ci.txt' in prerequisites['run']
assert prepare['outputs']['archive_sha256'] == '${{ steps.candidate.outputs.archive_sha256 }}'
assert prepare['outputs']['artifact_id'] == '${{ steps.upload.outputs.artifact-id }}'
assert prepare['steps'][-1]['uses'].startswith('actions/upload-artifact@')
assert prepare['steps'][-1]['if'] == "steps.candidate.outputs.artifact == 'true'"
assert all('environment' not in item for item in (prepare, reserve, publisher, finish))

assert reserve['permissions'] == finish['permissions'] == {'contents': 'write'}
assert reserve['needs'] == ['verify', 'prepare']
assert reserve['if'] == "github.event_name == 'push' && needs.prepare.outputs.version != ''"
assert 'git/ref/heads/main' in reserve['steps'][0]['run']
assert 'git/refs' in reserve['steps'][0]['run']
assert finish['needs'] == ['verify', 'prepare', 'publish']
assert finish['if'] == "${{ !cancelled() && needs.publish.result == 'success' }}"
assert finish['steps'][-1]['run'] == 'node .github/release-tools/release-github.mjs'

assert publisher['permissions'] == {'contents': 'read', 'id-token': 'write'}
assert publisher['needs'] == ['verify', 'prepare', 'reserve_tag']
assert "needs.prepare.outputs.version != ''" in publisher['if']
assert "needs.reserve_tag.result == 'success'" in publisher['if']
assert "github.event_name == 'workflow_dispatch' && needs.reserve_tag.result == 'skipped'" in publisher['if']
assert publisher['timeout-minutes'] == '30'
assert publisher['steps'][0]['with']['ref'] == '${{ github.sha }}'
assert finish['steps'][0]['with']['ref'] == '${{ github.sha }}'
for job in (publisher, finish):
    downloads = [step for step in job['steps'] if step.get('uses', '').startswith('actions/download-artifact@')]
    assert len(downloads) == 1
    assert downloads[0]['with']['artifact-ids'] == '${{ needs.prepare.outputs.artifact_id }}'
    assert all(step.get('uses', '').split('@', 1)[0] in ('', 'actions/checkout', 'actions/download-artifact', 'actions/setup-node')
               for step in job['steps'])
publisher_commands = '\n'.join(step.get('run', '') for step in publisher['steps'])
for forbidden in ('npm install', 'npm ci', 'pip ', 'apt-get', 'semantic-release', 'install-smoke', 'claude ', 'pi install'):
    assert forbidden not in publisher_commands
assert 'git/ref/heads/main' in publisher_commands
assert 'sha256sum --check' in publisher_commands
assert re.fullmatch(r'[a-f0-9]{64}', next(step['env']['NPM_CLI_SHA256'] for step in publisher['steps']
                                         if 'NPM_CLI_SHA256' in step.get('env', {})))
assert publisher['steps'][-1]['run'] == 'node .github/release-tools/release-publish.mjs'
assert publisher['steps'][-1]['env']['ARCHIVE_SHA256'] == '${{ needs.prepare.outputs.archive_sha256 }}'
assert publisher['steps'][-1]['env']['RECOVERY'] == "${{ github.event_name == 'workflow_dispatch' }}"
assert 'NPM_TOKEN' not in json.dumps(release)

for steps in (linux['steps'], prepare['steps']):
    tool_commands = '\n'.join(step.get('run', '') for step in steps)
    assert 'npm ci --prefix .github/release-tools --ignore-scripts' in tool_commands
    assert 'node .github/release-tools/check.mjs' in tool_commands
    assert 'npm audit --prefix .github/release-tools --audit-level=critical' in tool_commands
config = json.loads((root / '.releaserc.json').read_text())
assert config['branches'] == ['main']
assert config['plugins'][0][1]['releaseRules'] == [
    {'breaking': True, 'release': 'major'}, {'type': 'feat', 'release': 'minor'},
    {'type': '@(ci|test|build|chore|style)', 'release': False},
    {'type': '!(ci|test|build|chore|style)', 'release': 'patch'},
]
assert [plugin[0] if isinstance(plugin, list) else plugin for plugin in config['plugins']] == [
    '@semantic-release/commit-analyzer', '@semantic-release/release-notes-generator',
    './.github/release-tools/release-description.mjs',
]
tools = json.loads((root / '.github/release-tools/package.json').read_text())
lock = json.loads((root / '.github/release-tools/package-lock.json').read_text())
REGENERATE_LOCK = ('.github/release-tools/package-lock.json is out of sync with package.json '
                   '(check the update PR for a Renovate "Artifact update problem" comment); regenerate it with '
                   '`npm install --package-lock-only --ignore-scripts --prefix .github/release-tools`')
assert tools['private'] is True
assert lock['packages']['']['dependencies'] == tools['dependencies'], (
    f"{REGENERATE_LOCK}: package.json {tools['dependencies']} != lock {lock['packages']['']['dependencies']}")
assert set(tools['dependencies']) == {'semantic-release', 'conventional-changelog-conventionalcommits'}
for name, version in tools['dependencies'].items():
    assert re.fullmatch(r'\d+\.\d+\.\d+', version), f'{name} must be an exact version, got {version}'
    locked = lock['packages'].get('node_modules/' + name, {}).get('version')
    assert locked == version, f'{REGENERATE_LOCK}: {name} {version} is locked as {locked}'
for entry in lock['packages'].values():
    if 'resolved' in entry:
        assert entry['resolved'].startswith('https://registry.npmjs.org/')
        assert 'integrity' in entry
locked_npm = [entry for entry in lock['packages'].values() if 'npm' in entry.get('bin', {})]
assert len(locked_npm) == 1
assert tuple(map(int, locked_npm[0]['version'].split('.'))) >= (11, 21, 1)
# Keep the patchable copies fixed; npm's bundled copy remains an upstream blocker.
for path, minimum in {
    'node_modules/@actions/http-client/node_modules/undici': (6, 29, 1),
    'node_modules/undici': (7, 30, 1),
}.items():
    assert tuple(map(int, lock['packages'][path]['version'].split('.'))) >= minimum
assert 'bash tests/install-smoke.sh' in commands
assert 'tests/install-smoke.sh' in (root / '.github/release-tools/release-artifact.mjs').read_text()
manifest = json.loads((root / 'package.json').read_text())
assert manifest['scripts']['version'] == 'node .github/release-tools/release.mjs sync'
assert manifest['scripts']['prepublishOnly'] == 'npm run release:check'

renovate = workflows['renovate']
assert set(renovate['on']) == {'schedule', 'workflow_dispatch'}
action = renovate['jobs']['renovate']['steps'][-1]
assert action['with']['token'] == '${{ secrets.RENOVATE_TOKEN }}'
config = json.loads((root / '.github/renovate.json').read_text())
assert 'helpers:pinGitHubActionDigests' in config['extends']
assert config['automerge'] is False
minimum_python = next(rule for rule in config['packageRules']
                      if rule.get('matchPackageNames') == ['python'])
assert minimum_python['matchManagers'] == ['github-actions']
assert minimum_python['matchCurrentValue'] == python_version
assert minimum_python['enabled'] is False
assert not config.get('schedule'), 'The workflow owns scheduling so delayed/manual runs can create branches'
# npm 12 refuses registry tarballs of bundleDependencies packages while resolving (npm/cli#9800),
# so Renovate must regenerate the release-tools lockfile with npm 11 until that is fixed.
assert config['constraints'] == {'npm': '<12'}, 'Renovate lockfile updates need npm 11 (npm/cli#9800)'
pattern = re.compile(config['customManagers'][0]['matchStrings'][0].replace('(?<', '(?P<'))
dependencies = {}
for file in (root / '.github/workflows').glob('*.yml'):
    for match in pattern.finditer(file.read_text()):
        dependencies[match['depName']] = (match['datasource'], match['currentValue'])
assert {'rhysd/actionlint', '@earendil-works/pi-coding-agent', '@anthropic-ai/claude-code',
        'npm', 'ghcr.io/renovatebot/renovate'} <= dependencies.keys()
for datasource, version in dependencies.values():
    assert datasource in ('npm', 'github-releases', 'docker')
    assert re.fullmatch(r'v?\d+\.\d+\.\d+', version), version

# The action appends renovate-version to its default image. The regex manager
# must capture both parts of that exact input, not another image reference.
assert 'renovate-image' not in action['with']
workflow_text = (root / '.github/workflows/renovate.yml').read_text()
image_matches = [m for m in pattern.finditer(workflow_text)
                 if m['depName'] == 'ghcr.io/renovatebot/renovate']
assert len(image_matches) == 1
image = image_matches[0]
assert image['datasource'] == 'docker'
assert re.fullmatch(r'sha256:[0-9a-f]{64}', image['currentDigest'])
assert action['with']['renovate-version'] == f"{image['currentValue']}@{image['currentDigest']}"
# Simulate Renovate's in-place captured-value replacement for a version and digest update.
updated = workflow_text
for group, value in sorted((('currentValue', '45.99.1'), ('currentDigest', 'sha256:' + 'a' * 64)),
                           key=lambda pair: image.start(pair[0]), reverse=True):
    updated = updated[:image.start(group)] + value + updated[image.end(group):]
updated_action = yaml.load(updated, Loader=yaml.BaseLoader)['jobs']['renovate']['steps'][-1]
updated_match = pattern.search(updated)
assert updated_match['currentValue'] == '45.99.1'
assert updated_match['currentDigest'] == 'sha256:' + 'a' * 64
assert updated_action['with']['renovate-version'] == f"{updated_match['currentValue']}@{updated_match['currentDigest']}"
print('Pre-merge CI and trusted-source release workflow guards PASS')
