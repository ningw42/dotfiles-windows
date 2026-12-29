"""Moshi reconciliation using a native stand-in, real chezmoi/age and a scratch profile.

The CLI fixture models the v0.4.73 Windows release (x86_64 SHA-256
22014e159c3d0321ad04019c46a031dfc6f5ae27d69c7f1b776633426bab2060).
No PATH lookup of moshi-hook, desktop identity, agent config, or network.
"""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
import uuid
from pathlib import Path

from llm_test_support import write_age_fixture


ROOT = Path(__file__).resolve().parents[1]
HOOK = '.chezmoiscripts/run_after_moshi-pairing.ps1.tmpl'
PRIVATE_CHILD = '.chezmoitemplates/credentials/private-child.ps1.tmpl'
EXTRACT = '.chezmoitemplates/moshi/pairing-token.tmpl'
SETTINGS = 'dot_config/moshi/config.toml'
CHEZMOI = shutil.which('chezmoi')
PWSH = shutil.which('pwsh')
CSC = Path(os.environ.get('SystemRoot', '/')) / 'Microsoft.NET/Framework/v4.0.30319/csc.exe'
STATUS = 'status --json'
PAIR = 'pair'
API = 'https://api.getmoshi.app/api/v1'
UNPAIRED = json.dumps({'baseUrl': API, 'e2ee': {'policy': 'off'}, 'hooks': [], 'logPath': 'fixture/hook.log',
                       'paired': False, 'platform': 'other', 'secretStore': 'file', 'socketPath': 'fixture'})

# Only record known verbs, never arbitrary arguments/stdin/env; store only the
# expected digest. Echo pair's token to both pipes to catch diagnostic leaks.
CLI = r'''
using System;
using System.Collections;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
class Moshi {
    static string path(string name) { return Path.Combine(Environment.GetEnvironmentVariable("FIXTURE"), name); }
    static bool has(string name) { return File.Exists(path(name)); }
    static string read(string name) { return File.ReadAllText(path(name)); }
    static int Main(string[] args) {
        string verb = String.Join(" ", args);
        if (args.Any(a => a.Contains(" ")) || !new[]{"status --json", "pair"}.Contains(verb)) verb = "unknown";
        File.AppendAllText(path("calls"), verb + "\n");
        if (Console.In.ReadToEnd() != "") return 4;
        string token = Environment.GetEnvironmentVariable("MOSHI_PAIRING_TOKEN");
        if ((verb == "pair") != (token != null)) return 5;
        string endpoint = Environment.GetEnvironmentVariable("MOSHI_API_BASE");
        if (endpoint != (verb == "pair" ? read("endpoint") : null)) return 6;
        foreach (DictionaryEntry kv in Environment.GetEnvironmentVariables()) {
            string key = ((string)kv.Key).ToUpperInvariant();
            if (key.StartsWith("CHEZMOI_") || (key.StartsWith("MOSHI_") && key != "MOSHI_PAIRING_TOKEN" && key != "MOSHI_API_BASE")) return 6;
        }
        switch (verb) {
            case "status --json":
                Console.WriteLine(read("status"));
                return has("bad-exit") ? 1 : 0;
            case "pair":
                Console.WriteLine(token); Console.Error.WriteLine(token);
                using (SHA256 h = SHA256.Create()) {
                    string digest = BitConverter.ToString(h.ComputeHash(Encoding.UTF8.GetBytes(token))).Replace("-", "");
                    if (digest != read("digest") || has("reject")) return 7;
                }
                if (!has("no-op")) File.Copy(path("paired"), path("status"), true);
                return 0;
            default: return 8;
        }
    }
}
'''


@unittest.skipUnless(os.name == 'nt' and CSC.is_file() and PWSH and CHEZMOI,
                     'requires Windows .NET Framework compiler, PowerShell 7 and chezmoi')
class MoshiPairingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiled = tempfile.TemporaryDirectory(prefix='moshi fixture cli ')
        cls.addClassCleanup(compiled.cleanup)
        folder = Path(compiled.name)
        src = folder / 'fixture.cs'
        src.write_text(CLI, encoding='utf-8')
        cls.exe = folder / 'fixture.exe'
        subprocess.run([CSC, '/nologo', '/target:exe', '/out:' + str(cls.exe), src],
                       cwd=folder, capture_output=True, timeout=30, check=True)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="moshi ' ‘ ’ fixture ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / 'source'
        self.home = self.root / 'home'
        self.cli_state = self.root / 'cli-state'
        self.cli_state.mkdir()
        self.home.mkdir()
        self.local = self.home / 'AppData/Local'
        self.local.mkdir(parents=True)
        self.moshi = self.home / 'scoop/apps/moshi-hook/current/moshi-hook.exe'
        self.moshi.parent.mkdir(parents=True)
        shutil.copyfile(self.exe, self.moshi)
        self.config = self.root / 'config.json'
        self.identity = self.root / 'identity.txt'
        self.config.write_text('{}', encoding='utf-8')
        for name in (HOOK, PRIVATE_CHILD, EXTRACT, '.chezmoitemplates/moshi/executable', SETTINGS, '.chezmoiignore'):
            dest = self.source / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, dest)
        self.env = {k: v for k, v in os.environ.items() if k.upper() in
                    {'PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC'}}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), LOCALAPPDATA=str(self.local),
                        APPDATA=str(self.home / 'AppData/Roaming'), TMP=str(self.root), TEMP=str(self.root),
                        FIXTURE=str(self.cli_state))
        self.token = 'fixture.' + uuid.uuid4().hex + '=='
        self.unrelated = 'unrelated-' + uuid.uuid4().hex
        self.put('digest', hashlib.sha256(self.token.encode()).hexdigest().upper())
        self.put('endpoint', API)
        self.put('status', UNPAIRED)
        self.put('paired', json.dumps(dict(json.loads(UNPAIRED), paired=True, hostId='host_fixture', displayName='fixture')))
        recipient = write_age_fixture(self.identity, self.cm('age-keygen').stdout)
        self.config.write_text(json.dumps({
            'encryption': 'age', 'useBuiltinAge': True,
            'age': {'identity': str(self.identity), 'recipient': recipient},
            'interpreters': {'ps1': {'command': PWSH, 'args': ['-NoProfile', '-NonInteractive', '-File']}},
        }), encoding='utf-8')
        self.encrypt({'moshi_pairing_token': self.token, 'unrelated': self.unrelated})

    def put(self, name, value):
        (self.cli_state / name).write_text(value, encoding='utf-8')

    def calls(self):
        log = self.cli_state / 'calls'
        return log.read_text().splitlines() if log.exists() else []

    def run_child(self, args, stdin=None, env=None, ok=True):
        p = subprocess.run(args, input=stdin, env=self.env if env is None else env, cwd=self.root,
                           text=True, encoding='utf-8', capture_output=True, timeout=75)
        self.assertNotIn(self.token, p.stdout + p.stderr)
        self.assertNotIn(self.unrelated, p.stdout + p.stderr)
        self.assertEqual(p.returncode == 0, ok, p.stderr)
        return p

    def cm(self, *args, stdin=None, dest=None, ok=True):
        return self.run_child([CHEZMOI, '--config', self.config, '--destination', dest or self.home,
                               '--source', self.source, '--cache', self.root / 'cache', '--persistent-state',
                               self.root / 'parent-state', '--no-tty', '--no-pager', '--refresh-externals=never',
                               '--color=false', '--progress=false', *args], stdin=stdin, ok=ok)

    def encrypt(self, fields=None, raw=None):
        cipher = self.cm('encrypt', stdin=json.dumps(fields) if raw is None else raw).stdout
        (self.source / 'secrets.yaml.age').write_text(cipher, encoding='utf-8')

    def render(self):
        result = self.cm('execute-template', stdin=(self.source / HOOK).read_text('utf-8'))
        self.assertIn('Get-MoshiPairingEndpoint', result.stdout)
        script = self.root / 'rendered.ps1'
        script.write_text(result.stdout, encoding='utf-8')
        return script

    def assert_no_plaintext_files(self):
        for p in self.root.rglob('*'):
            if p.is_file():
                data = p.read_bytes()
                for secret in (self.token, self.unrelated):
                    for enc in ('utf-8', 'utf-16le'):
                        self.assertNotIn(secret.encode(enc), data, p)

    def test_preview_needs_no_identity_ciphertext_or_cli_and_scratch_dest_never_runs(self):
        self.identity.unlink()
        (self.source / 'secrets.yaml.age').unlink()
        self.moshi.unlink()
        self.assertIn('Get-MoshiPairingEndpoint', self.cm('diff').stdout)
        scratch = self.root / 'other-destination'
        scratch.mkdir()
        self.assertFalse(self.cm('execute-template', dest=scratch, stdin=(self.source / HOOK).read_text('utf-8')).stdout.strip())
        result = self.cm('apply', '--force')
        self.assertIn('winget configure -f configuration.dsc.yaml', result.stdout)
        self.assertEqual(self.calls(), [])

    def test_full_config_repairs_drift_without_managing_runtime_state(self):
        self.put('status', (self.cli_state / 'paired').read_text())
        config = self.home / '.config/moshi/config.toml'
        config.parent.mkdir(parents=True)
        config.write_text('[gateway]\nauto_update = "auto"\ninline_visuals = false\nextra_key = 1\n')
        state = self.local / 'Moshi'
        state.mkdir()
        for name in ('host.json', 'secrets.json', 'service.log'):
            (state / name).write_bytes(b'host-owned fixture')
            # Even an accidental source under this directory is ignored.
            stray = self.source / 'AppData/Local/Moshi' / name
            stray.parent.mkdir(parents=True, exist_ok=True)
            stray.write_bytes(b'wrong replacement')
        self.assertIn('config.toml', self.cm('diff').stdout)
        self.cm('apply', '--force')
        self.assertEqual(config.read_text('utf-8'), (ROOT / SETTINGS).read_text('utf-8'))
        gateway = tomllib.loads(config.read_text('utf-8'))['gateway']
        self.assertEqual(gateway['auto_update'], 'off')
        self.assertIs(gateway['inline_visuals'], True)
        self.assertNotIn('extra_key', gateway)
        self.assertNotIn('config.toml', self.cm('diff', str(config)).stdout)
        self.assertEqual(self.calls(), [STATUS])  # the pairing CLI isn't a second settings writer
        for path in state.iterdir():
            self.assertEqual(path.read_bytes(), b'host-owned fixture')

    def test_real_isolated_apply_pairs_once(self):
        self.cm('apply', '--force')
        self.assertEqual(self.calls(), [STATUS, PAIR, STATUS])
        self.identity.unlink()  # subsequent paired applies must NOT decrypt
        (self.source / 'secrets.yaml.age').unlink()
        self.put('calls', '')
        self.cm('apply', '--force')
        self.assertEqual(self.calls(), [STATUS])
        self.assert_no_plaintext_files()

    def test_null_optional_fields_and_new_api_path_still_pair(self):
        self.put('status', json.dumps({'paired': False, 'error': None, 'hostId': None,
                                       'baseUrl': 'https://API.GetMoshi.App:443/api/v17'}))
        self.put('endpoint', 'https://api.getmoshi.app/api/v17')
        self.put('paired', json.dumps({'paired': True, 'error': None, 'hostId': 'host_fixture'}))
        self.cm('apply', '--force')
        self.assertEqual(self.calls(), [STATUS, PAIR, STATUS])

    def test_missing_or_empty_field_skips_pairing_with_notice(self):
        for fields in ({'unrelated': self.unrelated}, {'moshi_pairing_token': ''}):
            self.put('calls', '')
            self.encrypt(fields)
            p = self.cm('apply', '--force')
            self.assertIn('pairing skipped because moshi_pairing_token is not set', p.stdout)
            self.assertEqual(self.calls(), [STATUS])

    def test_unknown_status_failures_never_advance(self):
        script = self.render()
        unpaired = json.loads(UNPAIRED)
        for raw in ('garbage', '{}', 'true', '[]', '{"status":{"paired":false}}',
                    '{"paired":"false"}', '{"paired":null}', '{"paired":0}',
                    UNPAIRED.replace('"paired": false', '"paired": true,"paired": false'),
                    UNPAIRED.replace('"paired": false', '"PAIRED": true,"paired": false'),
                    json.dumps(dict(unpaired, error='failure')), json.dumps(dict(unpaired, error=False)),
                    json.dumps(dict(unpaired, hostId='host_fixture')), json.dumps(dict(unpaired, hostId='')),
                    json.dumps(dict(unpaired, paired=True)), json.dumps(dict(unpaired, paired=True, hostId=None)),
                    json.dumps(dict(unpaired, paired=True, hostId='  ')), json.dumps(dict(unpaired, paired=True, hostId=1)),
                    UNPAIRED):
            with self.subTest(raw=raw):
                self.put('calls', '')
                self.put('status', raw)
                if raw == UNPAIRED:
                    self.put('bad-exit', '')
                p = self.run_child([PWSH, '-NoProfile', '-NonInteractive', '-File', script], ok=False)
                self.assertIn('local status failed', p.stderr)
                self.assertEqual(self.calls(), [STATUS])

    def test_untrusted_or_malformed_registration_endpoint_never_advances(self):
        script = self.render()
        for base in (None, 42, '/api/v1', 'http://api.getmoshi.app/api/v1',
                     'https://other.invalid/api/v1', 'https://api.getmoshi.app.other.invalid/',
                     'https://api.getmoshi.app@other.invalid/', 'https://user@api.getmoshi.app/',
                     'https://@api.getmoshi.app/', 'https://api.getmoshi.app:444/api/v1',
                     'https://ａｐｉ.getmoshi.app/api/v1', API + '?query', API + '#fragment'):
            with self.subTest(base=base):
                self.put('calls', '')
                self.put('status', json.dumps({'paired': False, 'baseUrl': base}))
                p = self.run_child([PWSH, '-NoProfile', '-NonInteractive', '-File', script], ok=False)
                self.assertIn('local status failed', p.stderr)
                self.assertEqual(self.calls(), [STATUS])

    def test_false_status_with_existing_host_metadata_is_not_fresh(self):
        # v0.4.73 sends exactly the unpaired status (with success) when its
        # plaintext host ID record is damaged. It must not be overwritten.
        record = self.local / 'Moshi/host.json'
        record.parent.mkdir()
        record.write_text('broken fixture host metadata', encoding='utf-8')
        self.assertIn('local status failed', self.cm('apply', '--force', ok=False).stderr)
        self.assertEqual(self.calls(), [STATUS])
        self.assertEqual(record.read_text(), 'broken fixture host metadata')

    def test_malformed_secret_or_decrypt_error_is_not_an_optional_absence(self):
        for value in [None, 42, [self.token], ' ', self.token + '\n', 'x\0' + self.token]:
            with self.subTest(type=type(value)):
                self.put('calls', '')
                self.encrypt({'moshi_pairing_token': value})
                self.assertIn('token extraction failed', self.cm('apply', '--force', ok=False).stderr)
                self.assertEqual(self.calls(), [STATUS])
        self.encrypt(raw='invalid: [ ' + self.unrelated)
        self.assertIn('token extraction failed', self.cm('apply', '--force', ok=False).stderr)
        self.identity.unlink()
        self.assertIn('token extraction failed', self.cm('apply', '--force', ok=False).stderr)
        self.assert_no_plaintext_files()

    def test_only_pair_receives_token_and_child_controls_do_not_redirect_or_log_it(self):
        # Observe the real extraction child's environment from its stdin template.
        # Reject the fixture controls without printing their values.
        extract = self.source / EXTRACT
        extract.write_text('{{ if or (env "MOSHI_API_BASE") (env "MOSHI_PAIRING_TOKEN") (env "MOSHI_STATE_DIR") }}'
                           '{{ fail "inherited Moshi controls" }}{{ end }}' + extract.read_text('utf-8'), encoding='utf-8')
        script = self.render()
        trap = self.root / 'must-not-exist'
        env = dict(self.env, CHEZMOI_OUTPUT=str(trap), CHEZMOI_CONFIG=str(trap), CHEZMOI_CACHE_DIR=str(trap),
                   CHEZMOI_PERSISTENT_STATE_FILE=str(trap), CHEZMOI_DEBUG='true', CHEZMOI_VERBOSE='true',
                   MOSHI_API_BASE='https://api.getmoshi.app.other.invalid', MOSHI_PAIRING_TOKEN='inherited-wrong-token',
                   MOSHI_STATE_DIR=str(trap))
        self.put('reject', '')
        p = self.run_child([PWSH, '-NoProfile', '-NonInteractive', '-File', script], env=env, ok=False)
        self.assertIn('pairing failed', p.stderr)
        self.assertEqual(self.calls(), [STATUS, PAIR])
        (self.cli_state / 'reject').unlink()
        self.put('no-op', '')
        self.put('calls', '')
        p = self.run_child([PWSH, '-NoProfile', '-NonInteractive', '-File', script], env=env, ok=False)
        self.assertIn('could not be confirmed', p.stderr)
        self.assertEqual(self.calls(), [STATUS, PAIR, STATUS])
        self.assertFalse(trap.exists())
        self.assert_no_plaintext_files()


if __name__ == '__main__':
    unittest.main()
