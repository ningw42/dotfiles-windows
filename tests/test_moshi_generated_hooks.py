"""Scratch-profile generation, contract validation and publication; no live agent installs."""

import base64
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('moshi_hooks', ROOT / '.chezmoitemplates/moshi/generate_hooks.py')
hooks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hooks)


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding='utf-8')


PI = '.pi/agent/extensions/moshi-hooks.ts'
COPILOT = '.copilot/hooks/moshi-hooks.json'
MODULES = '.claude/moshi-plugin/hooks/hooks.json'
CLAUDE_SKILL = '.claude/skills/moshi-visuals/SKILL.md'
CODEX_SKILL = '.codex/skills/moshi-visuals/SKILL.md'
# Stand-ins for a future release: new schemas, names and formatting are fine
# for files hosted verbatim; new paths or changed mirrored declarations aren't.
OUTPUTS = {
    PI: 'export default function activate() {} // 雪',
    '.config/opencode/plugins/moshi-hooks.ts': 'export default { setup() {} }',
    '.config/opencode/plugins/moshi-hooks-tui/tui.js': 'export default {}',
    COPILOT: {'hooks': {}, 'version': 2},
    '.claude/moshi-plugin/.claude-plugin/plugin.json': {'name': 'moshi-hook', 'future-key': True},
    '.claude/moshi-plugin/hooks/register.ts': 'export const install = () => {}',
    MODULES: {'modules': ['./register.ts'], 'upstream': True},
    CLAUDE_SKILL: '# Claude release fixture\n雪\n',
    CODEX_SKILL: '# Codex release fixture\n',
}


def stage_fixture(stage, declarations):
    put(stage / hooks.CLAUDE_SETTINGS,
        {'hooks': declarations['claude'], 'env': {'CLAUDE_CODE_PLUGIN_DIRS': str(stage / hooks.CLAUDE_PLUGIN)}})
    put(stage / hooks.CODEX_HOOKS, {'hooks': declarations['codex']})
    put(stage / hooks.CODEX_CONFIG, '[features]\nhooks=true\ndaemon_auto_start=false\n')
    for key, contents in OUTPUTS.items():
        put(stage / key, contents)


class MoshiHooksTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="moshi profile ' ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.stage, self.home = self.root / 'scratch', self.root / 'home'
        self.exe = self.root / 'Programs' / 'Moshi Hook' / 'bin' / 'moshi-hook.exe'
        # The publisher accepts the template renderer's already-expanded maps.
        self.declarations = {agent: {'Stop': [{'hooks': [{'type': 'command', 'command': f'{agent}-fixture'}]}]}
                             for agent in ('claude', 'codex')}
        stage_fixture(self.stage, self.declarations)

    def publish(self):
        hooks.publish(self.home, hooks.validate(self.stage, self.declarations))

    def test_stdin_request_drives_scratch_generation_and_publication(self):
        def install(exe, stage):
            self.assertEqual(exe, self.exe)
            self.assertNotEqual(stage, self.home)
            stage_fixture(stage, self.declarations)

        request = {'exe': str(self.exe), 'home': str(self.home), 'hooks': self.declarations}
        stdin = io.BytesIO(base64.b64encode(json.dumps(request).encode()) + b'\r\n')
        with patch.object(hooks, 'generate', side_effect=install) as generate:
            hooks.main(stdin)
        generate.assert_called_once()
        self.assertEqual((self.home / PI).read_bytes(), (self.stage / PI).read_bytes())

    def test_sandbox_does_not_inherit_agent_paths_or_credentials(self):
        def inspect(args, *, cwd, env, stdin, **kw):
            self.assertEqual(args, [self.exe, 'install', '--target', 'claude,codex,copilot,opencode,pi'])
            self.assertEqual(stdin, subprocess.DEVNULL)
            self.assertEqual(cwd, self.home)
            self.assertTrue(env['MOSHI_SOCKET_PATH'].startswith(r'\\.\pipe\chezmoi-moshi-'))
            for k in ('CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'PI_CODING_AGENT_DIR', 'MOSHI_PAIRING_TOKEN', 'OPENCODE_CONFIG_DIR'):
                self.assertNotIn(k, env)
            self.assertIn('daemon_auto_start = false', (cwd / hooks.CODEX_CONFIG).read_text())
            config = Path(env['MOSHI_HOOK_CONFIG_DIR']) / 'config.toml'
            self.assertIs(tomllib.loads(config.read_text('utf-8'))['gateway']['inline_visuals'], True)
        self.home.mkdir()
        with patch.dict('os.environ', {'SystemRoot': str(self.root), 'CODEX_HOME': 'live', 'MOSHI_PAIRING_TOKEN': 'no'}), \
             patch.object(hooks.subprocess, 'run', side_effect=inspect) as process:
            hooks.generate(self.exe, self.home)
            process.assert_called_once()

    def test_publishes_all_five_without_touching_shared_settings(self):
        for key in (*hooks.SHARED, '.config/opencode/cli.json', '.copilot/hooks/herdr.json'):
            put(self.home / key, 'keep')
        self.publish()
        for key in OUTPUTS:
            self.assertEqual((self.home / key).read_bytes(), (self.stage / key).read_bytes())
        paths = [self.home / key for key in (*OUTPUTS, hooks.RECEIPT)]
        before = [p.stat().st_mtime_ns for p in paths]
        self.publish()
        self.assertEqual(before, [p.stat().st_mtime_ns for p in paths])
        for key in (*hooks.SHARED, '.config/opencode/cli.json', '.copilot/hooks/herdr.json'):
            self.assertEqual((self.home / key).read_text(), 'keep')
        with (self.stage / PI).open('a', encoding='utf-8') as f:
            f.write('// compatible update')
        self.publish()
        self.assertTrue((self.home / PI).read_text('utf-8').endswith('// compatible update'))

    def test_non_owned_or_locally_modified_files_block_all_publication(self):
        put(self.home / MODULES, 'my file')
        with self.assertRaisesRegex(ValueError, 'unowned'):
            self.publish()
        self.assertFalse((self.home / COPILOT).exists())
        (self.home / MODULES).unlink()
        self.publish()
        put(self.home / MODULES, 'local edit after first apply')
        with self.assertRaisesRegex(ValueError, 'modified'):
            self.publish()
        self.assertEqual((self.home / MODULES).read_text(), 'local edit after first apply')

    def test_skills_follow_the_hook_receipt_and_preserve_unowned_content(self):
        # A foreign marker blocks even unrelated writes; a matching upstream
        # install can be adopted without taking ownership of its sibling files.
        marker = self.home / CODEX_SKILL
        notes = marker.with_name('notes.md')
        put(notes, 'private notes')
        put(marker, 'private skill')
        with self.assertRaisesRegex(ValueError, 'unowned'):
            self.publish()
        self.assertEqual(marker.read_text(), 'private skill')
        self.assertFalse((self.home / CLAUDE_SKILL).exists())
        self.assertFalse((self.home / hooks.RECEIPT).exists())
        marker.write_bytes((self.stage / CODEX_SKILL).read_bytes())
        self.publish()
        for key in (CLAUDE_SKILL, CODEX_SKILL):
            put(self.stage / key, f'new release: {key}')
        self.publish()
        receipt = self.home / hooks.RECEIPT
        previous = receipt.read_bytes()
        for key in (CLAUDE_SKILL, CODEX_SKILL):
            data = (self.stage / key).read_bytes()
            self.assertEqual((self.home / key).read_bytes(), data)
            self.assertEqual(json.loads(previous)['files'][key], hashlib.sha256(data).hexdigest())
        put(self.home / CLAUDE_SKILL, 'local edit')
        put(self.stage / CODEX_SKILL, 'next release')
        with self.assertRaisesRegex(ValueError, 'modified'):
            self.publish()
        self.assertEqual((self.home / CLAUDE_SKILL).read_text(), 'local edit')
        self.assertNotEqual(marker.read_bytes(), (self.stage / CODEX_SKILL).read_bytes())
        self.assertEqual(receipt.read_bytes(), previous)
        self.assertEqual(notes.read_text(), 'private notes')

    def test_redirected_skill_directory_or_marker_blocks_publication(self):
        outside = self.root / 'outside'
        put(outside / 'SKILL.md', 'foreign skill')
        for key, directory in ((CLAUDE_SKILL, True), (CODEX_SKILL, False)):
            with self.subTest(key=key):
                marker = self.home / key
                link = marker.parent if directory else marker
                link.parent.mkdir(parents=True)
                try:
                    link.symlink_to(outside if directory else outside / 'SKILL.md', target_is_directory=directory)
                except OSError as error:
                    self.skipTest(f'symlink not available: {error}')
                with self.assertRaisesRegex(ValueError, 'Unexpected file type'):
                    self.publish()
                self.assertTrue(link.is_symlink())
                self.assertEqual((outside / 'SKILL.md').read_text(), 'foreign skill')
                self.assertFalse((self.home / PI).exists())
                link.unlink()

    def test_shared_publisher_and_moshi_keep_separate_skill_outputs(self):
        # Exercise the actual shared publisher against the repository's source
        # declarations. Only its external source contents are test fixtures.
        sources = tomllib.loads((ROOT / '.chezmoidata.toml').read_text('utf-8'))['agent_skills']['sources']
        for source, skill, relative in (
            ('humanlayer', 'show-me', 'plugins/show-me/skills/show-me'),
            ('mattpocock-skills', 'grilling', 'skills/grilling'),
        ):
            root = self.home / sources[source]['directory']
            put(root / 'LICENSE', 'fixture license')
            put(root / relative / 'SKILL.md', f'---\nname: {skill}\ndescription: fixture\n---\n')
        shared = self.home / '.agents/skills'
        # Native shared publication requires directory symlink support.
        try:
            (self.root / 'probe').symlink_to(self.home, target_is_directory=True)
        except OSError as error:
            self.skipTest(f'directory symlink not available: {error}')
        def publish_shared():
            command = [sys.executable, '-I', '-B', ROOT / 'manage_skills.py', '--home', self.home]
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

        publish_shared()
        self.publish()
        changed = '---\nname: grilling\ndescription: updated fixture\n---\n'
        put(self.home / sources['mattpocock-skills']['directory'] / 'skills/grilling/SKILL.md', changed)
        publish_shared()
        self.assertEqual({p.name for p in shared.iterdir()}, {'show-me', 'grilling'})
        self.assertEqual((shared / 'grilling/SKILL.md').read_text('utf-8'), changed)
        for key in (CLAUDE_SKILL, CODEX_SKILL):
            marker = self.home / key
            self.assertFalse(marker.parent.is_symlink())
            self.assertEqual(marker.read_bytes(), (self.stage / key).read_bytes())

    def test_detects_new_or_changed_contract_before_publishing(self):
        extra = self.stage / '.pi/new-sidecar.json'
        put(extra, {})
        with self.assertRaisesRegex(ValueError, 'new-sidecar'):
            self.publish()
        extra.unlink()
        missing = self.stage / COPILOT
        missing.unlink()
        with self.assertRaisesRegex(ValueError, 'generated files'):
            self.publish()
        put(missing, OUTPUTS[COPILOT])
        for path, drift in (
            (hooks.CODEX_HOOKS, {'hooks': {}}),
            (hooks.CODEX_HOOKS, '{"hooks": {}, "hooks": ' + json.dumps(self.declarations['codex']) + '}'),
            (hooks.CLAUDE_SETTINGS, {'hooks': self.declarations['claude']}),
            (hooks.CODEX_CONFIG, '[features]\nhooks=1\ndaemon_auto_start=false\n'),
        ):
            with self.subTest(path=path):
                file = self.stage / path
                before = file.read_bytes()
                put(file, drift)
                with self.assertRaisesRegex(ValueError, 'declaration'):
                    self.publish()
                file.write_bytes(before)
        self.assertFalse(self.home.exists())

    def test_invalid_verbatim_outputs_block_publication(self):
        for key, corrupt in ((PI, b'\xff'), (COPILOT, b'{} garbage'), (MODULES, b'[NaN]'),
                             (COPILOT, '{}'.encode('utf-16'))):
            with self.subTest(key=key, data=corrupt):
                path = self.stage / key
                before = path.read_bytes()
                path.write_bytes(corrupt)
                with self.assertRaisesRegex(ValueError, key):
                    self.publish()
                self.assertFalse(self.home.exists())
                path.write_bytes(before)

    def test_out_of_inventory_receipt_cannot_authorize_publication(self):
        receipt = self.home / hooks.RECEIPT
        put(receipt, {'schema': 1, 'files': {hooks.CODEX_CONFIG: 'a' * 64}})
        before = receipt.read_bytes()
        with self.assertRaisesRegex(ValueError, 'Unrecognized Moshi receipt'):
            self.publish()
        self.assertEqual(receipt.read_bytes(), before)
        self.assertFalse((self.home / PI).exists())

    def test_redirected_parent_cannot_escape_destination(self):
        self.home.mkdir()
        outside = self.root / 'outside'
        outside.mkdir()
        try:
            (self.home / '.pi').symlink_to(outside, target_is_directory=True)
        except OSError as error:
            self.skipTest(f'directory symlink not available: {error}')
        with self.assertRaisesRegex(ValueError, 'Unexpected file type'):
            self.publish()
        self.assertFalse(any(outside.iterdir()))
