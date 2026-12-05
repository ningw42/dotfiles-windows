"""Scratch-profile generation, contract validation and publication; no live agent installs."""

import base64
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
sys.path.insert(0, str(ROOT))
import manage_skills as skills_publisher  # noqa: E402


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
HOOK_OUTPUTS = {
    PI: 'export default function activate() {} // 雪',
    '.config/opencode/plugins/moshi-hooks.ts': 'export default { setup() {} }',
    '.config/opencode/plugins/moshi-hooks-tui/tui.js': 'export default {}',
    COPILOT: {'hooks': {}, 'version': 2},
    '.claude/moshi-plugin/.claude-plugin/plugin.json': {'name': 'moshi-hook', 'future-key': True},
    '.claude/moshi-plugin/hooks/register.ts': 'export const install = () => {}',
    MODULES: {'modules': ['./register.ts'], 'upstream': True},
}
SKILL_OUTPUTS = {
    CLAUDE_SKILL: '---\nname: moshi-visuals\ndescription: Claude release fixture\n---\n# Claude release fixture\n雪\n',
    CODEX_SKILL: '---\nname: moshi-visuals\ndescription: Codex release fixture\n---\n# Codex release fixture\n',
}
OUTPUTS = {**HOOK_OUTPUTS, **SKILL_OUTPUTS}


def stage_fixture(stage, declarations):
    put(stage / 'moshi-config/config.toml', '[gateway]\ninline_visuals = true\n')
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
        for case, kwargs, expected_targets in (
            ('default-five', {}, 'claude,codex,copilot,opencode,pi'),
            ('scoped-skills', {'targets': 'claude,codex'}, 'claude,codex'),
        ):
            with self.subTest(case=case):
                stage = self.root / f'sandbox-{case}'
                stage.mkdir()

                def inspect(args, *, cwd, env, stdin, **kw):
                    self.assertEqual(args, [self.exe, 'install', '--target', expected_targets])
                    self.assertEqual(stdin, subprocess.DEVNULL)
                    self.assertEqual(cwd, stage)
                    self.assertTrue(env['MOSHI_SOCKET_PATH'].startswith(r'\\.\pipe\chezmoi-moshi-'))
                    for k in ('CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'PI_CODING_AGENT_DIR', 'MOSHI_PAIRING_TOKEN', 'OPENCODE_CONFIG_DIR'):
                        self.assertNotIn(k, env)
                    self.assertIn('daemon_auto_start = false', (cwd / hooks.CODEX_CONFIG).read_text())
                    config = Path(env['MOSHI_HOOK_CONFIG_DIR']) / 'config.toml'
                    self.assertIs(tomllib.loads(config.read_text('utf-8'))['gateway']['inline_visuals'], True)

                with patch.dict('os.environ', {'SystemRoot': str(self.root), 'CODEX_HOME': 'live', 'MOSHI_PAIRING_TOKEN': 'no'}), \
                     patch.object(hooks.subprocess, 'run', side_effect=inspect) as process:
                    hooks.generate(self.exe, stage, **kwargs)
                    process.assert_called_once()

    def test_publishes_only_seven_hooks_without_touching_shared_settings_or_skills(self):
        for key in (*hooks.SHARED, '.config/opencode/cli.json', '.copilot/hooks/herdr.json'):
            put(self.home / key, 'keep')
        self.publish()
        for key in HOOK_OUTPUTS:
            self.assertEqual((self.home / key).read_bytes(), (self.stage / key).read_bytes())
        for key in SKILL_OUTPUTS:
            self.assertFalse((self.home / key).exists())
        receipt_data = json.loads((self.home / hooks.RECEIPT).read_bytes())
        self.assertEqual(set(receipt_data['files']), set(HOOK_OUTPUTS))
        paths = [self.home / key for key in (*HOOK_OUTPUTS, hooks.RECEIPT)]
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

    def test_skill_paths_in_home_including_symlinks_are_untouched_by_hook_publisher(self):
        # Skills are owned by the unified skill publisher (delivered as directory symlinks).
        # The Moshi hook publisher must neither write nor reject skill paths in home.
        skill_target = self.root / 'external-skill-store' / 'moshi-visuals'
        put(skill_target / 'SKILL.md', 'owned by unified skill publisher\n')
        for key in (CLAUDE_SKILL, CODEX_SKILL):
            link = (self.home / key).parent
            link.parent.mkdir(parents=True, exist_ok=True)
            try:
                link.symlink_to(skill_target, target_is_directory=True)
            except OSError as error:
                self.skipTest(f'symlink not available: {error}')
        self.publish()
        for key in HOOK_OUTPUTS:
            self.assertEqual((self.home / key).read_bytes(), (self.stage / key).read_bytes())
        for key in (CLAUDE_SKILL, CODEX_SKILL):
            link = (self.home / key).parent
            self.assertTrue(link.is_symlink())
            self.assertEqual((self.home / key).read_text('utf-8'), 'owned by unified skill publisher\n')
        receipt_data = json.loads((self.home / hooks.RECEIPT).read_bytes())
        self.assertEqual(set(receipt_data['files']), set(HOOK_OUTPUTS))

    def test_moshi_hook_generator_and_unified_skill_publisher_coexist_without_collision(self):
        # Exercise both the Moshi hook generator (7 hook files) and the unified
        # skill publisher (archives + herdr-core + moshi-visuals) in one home.
        try:
            (self.root / 'probe').symlink_to(self.stage, target_is_directory=True)
        except OSError as error:
            self.skipTest(f'directory symlink not available: {error}')
        self.home.mkdir(exist_ok=True)
        local_app = self.root / 'localappdata'
        moshi_exe = local_app / 'Programs/Moshi Hook/bin/moshi-hook.exe'
        put(moshi_exe, 'moshi')
        hc_exe = self.home / 'scoop/apps/herdr-core/current/herdr-core.exe'
        put(hc_exe, 'herdr-core')

        catalog = tomllib.loads((ROOT / '.chezmoidata/agent-skills.toml').read_text('utf-8'))
        archives = catalog['agent_skills']['archives']
        put(self.home / archives['humanlayer']['directory'] / 'LICENSE', 'HL license\n')
        put(self.home / archives['humanlayer']['directory'] / 'plugins/show-me/skills/show-me/SKILL.md',
            '---\nname: show-me\ndescription: show me\n---\n')
        put(self.home / archives['mattpocock-skills']['directory'] / 'LICENSE', 'Matt license\n')
        put(self.home / archives['mattpocock-skills']['directory'] / 'skills/grilling/SKILL.md',
            '---\nname: grilling\ndescription: grilling v1\n---\n')

        moshi_skills = {
            CLAUDE_SKILL: SKILL_OUTPUTS[CLAUDE_SKILL],
            CODEX_SKILL: SKILL_OUTPUTS[CODEX_SKILL],
        }

        class CoexistenceRunner:
            def run_stdout(self, executable, args):
                return b'# hc manual (herdr-core)\n\nCoexistence manual.\n'

            def run_moshi_install(self, executable, stage, targets):
                for key, content in moshi_skills.items():
                    put(stage / key, content)

        def publish_skills():
            return skills_publisher.publish(
                self.home,
                ROOT / '.chezmoidata/agent-skills.toml',
                env={'LOCALAPPDATA': str(local_app)},
                runner=CoexistenceRunner(),
            )

        # Phase 1 (run_onchange_before): Moshi hooks publish 7 hook files.
        self.publish()
        # Phase 2 (run_after): Unified skill publisher publishes archives + binaries + moshi-visuals.
        first_skills = publish_skills()
        self.assertEqual(set(first_skills.targets['agents']), {'grilling', 'herdr-core', 'show-me'})
        self.assertEqual(set(first_skills.targets['claude']), {'grilling', 'herdr-core', 'moshi-visuals', 'show-me'})
        self.assertEqual(first_skills.targets['codex'], ('moshi-visuals',))

        # Update both a Moshi hook and archive + Moshi skills cleanly without colliding.
        with (self.stage / PI).open('a', encoding='utf-8') as f:
            f.write('// updated hook\n')
        put(self.home / archives['mattpocock-skills']['directory'] / 'skills/grilling/SKILL.md',
            '---\nname: grilling\ndescription: grilling v2\n---\n')
        moshi_skills[CODEX_SKILL] = '---\nname: moshi-visuals\ndescription: Codex v2\n---\n# Codex v2\n'

        self.publish()
        publish_skills()

        self.assertTrue((self.home / PI).read_text('utf-8').endswith('// updated hook\n'))
        self.assertIn('grilling v2', (self.home / '.claude/skills/grilling/SKILL.md').read_text('utf-8'))
        self.assertIn('Codex v2', (self.home / CODEX_SKILL).read_text('utf-8'))
        self.assertTrue((self.home / CLAUDE_SKILL).parent.is_symlink())
        self.assertTrue((self.home / CODEX_SKILL).parent.is_symlink())
        hook_receipt = json.loads((self.home / hooks.RECEIPT).read_bytes())
        self.assertEqual(set(hook_receipt['files']), set(HOOK_OUTPUTS))

        # Uninstalling Moshi retires its skill symlinks while leaving hooks intact.
        moshi_exe.unlink()
        retired = publish_skills()
        self.assertEqual(retired.removed, ('moshi-visuals',))
        self.assertFalse((self.home / CLAUDE_SKILL).parent.exists())
        self.assertFalse((self.home / CODEX_SKILL).parent.exists())
        self.assertTrue((self.home / PI).is_file())

    def test_detects_new_or_changed_contract_before_publishing(self):
        for rel_extra in ('.pi/new-sidecar.json', '.agents/skills/moshi-visuals/SKILL.md'):
            with self.subTest(extra=rel_extra):
                extra = self.stage / rel_extra
                put(extra, {})
                with self.assertRaisesRegex(ValueError, Path(rel_extra).name):
                    self.publish()
                self.assertFalse(self.home.exists())
                extra.unlink()
        for removed in (COPILOT, CLAUDE_SKILL, CODEX_SKILL):
            with self.subTest(removed=removed):
                missing = self.stage / removed
                missing.unlink()
                with self.assertRaisesRegex(ValueError, 'generated files'):
                    self.publish()
                put(missing, OUTPUTS[removed])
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
        for key, corrupt in ((PI, b'\xff'), (CLAUDE_SKILL, b'\xff'), (COPILOT, b'{} garbage'),
                             (MODULES, b'[NaN]'), (COPILOT, '{}'.encode('utf-16'))):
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
        for rogue in (hooks.CODEX_CONFIG, CLAUDE_SKILL, CODEX_SKILL):
            with self.subTest(rogue=rogue):
                put(receipt, {'schema': 1, 'files': {rogue: 'a' * 64}})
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
